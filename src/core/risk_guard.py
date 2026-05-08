"""사전 거래 검사 + Kill switch.

모든 주문은 거래소로 나가기 전에 RiskGuard를 통과해야 한다.
검사 항목: position limit, rate limit, in-flight 한도, kill switch 상태.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from src.core.position_tracker import PositionTracker
from src.exchange.adapter import AssetSpec, ExchangeAdapter, OrderType, Side


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reason: str = ""


class RiskGuard:
    """주문 발행 전 검사 + 비상 정지."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        positions: PositionTracker,
        rate_limit_per_sec: int = 45,
        max_in_flight: int = 200,
    ) -> None:
        self._adapter = adapter
        self._positions = positions
        self._rate_limit = rate_limit_per_sec
        self._max_in_flight = max_in_flight

        self._asset_limits: dict[str, int] = {}
        self._sent_times: deque[float] = deque()
        self._in_flight: set[int] = set()
        self._kill_switch = False
        self._reject_counts: dict[str, int] = {}

    # ---------------- 동적 설정 ----------------
    def update_limits(self, assets: list[AssetSpec], override: dict[str, int]) -> None:
        for a in assets:
            self._asset_limits[a.symbol] = override.get(a.symbol, a.position_limit)
        for sym, lim in override.items():
            self._asset_limits[sym] = lim

    def update_rate_limit(self, per_sec: int) -> None:
        self._rate_limit = per_sec

    def update_max_in_flight(self, n: int) -> None:
        self._max_in_flight = n

    # ---------------- 검사 ----------------
    def pretrade_check(self, asset: str, side: Side, qty: int) -> CheckResult:
        if self._kill_switch:
            return self._reject("kill_switch")

        now = time.monotonic()
        # 1초 윈도우 밖의 송신 기록 제거
        while self._sent_times and now - self._sent_times[0] > 1.0:
            self._sent_times.popleft()

        if len(self._sent_times) >= self._rate_limit:
            return self._reject("rate_limit")

        if len(self._in_flight) >= self._max_in_flight:
            return self._reject("max_in_flight")

        limit = self._asset_limits.get(asset)
        if limit is not None:
            cur = self._positions.get(asset).net
            projected = cur + int(side) * qty
            if abs(projected) > limit:
                return self._reject(f"position_limit({asset}:{projected}>{limit})")

        return CheckResult(True)

    def record_send(self, client_order_id: int) -> None:
        self._sent_times.append(time.monotonic())
        self._in_flight.add(client_order_id)

    def record_complete(self, client_order_id: int) -> None:
        self._in_flight.discard(client_order_id)

    def in_flight_count(self) -> int:
        return len(self._in_flight)

    def reject_counts(self) -> dict[str, int]:
        return dict(self._reject_counts)

    def _reject(self, reason: str) -> CheckResult:
        # WHY: 거부 사유 카운터를 대시보드에 띄우면 어떤 한도가 걸리는지 즉각 보임.
        key = reason.split("(")[0]
        self._reject_counts[key] = self._reject_counts.get(key, 0) + 1
        return CheckResult(False, reason)

    # ---------------- Kill switch ----------------
    @property
    def kill_switch_on(self) -> bool:
        return self._kill_switch

    async def trigger_kill_switch(self) -> None:
        """전체 정지 + 미체결 취소 + 시장가 청산. 한 번만 실효."""
        if self._kill_switch:
            return
        self._kill_switch = True

        try:
            await self._adapter.cancel_all()
        except Exception:
            # WHY: kill switch는 best-effort. 한 단계 실패해도 다음 단계는 계속.
            pass

        for sym, pos in self._positions.all().items():
            if pos.net == 0:
                continue
            side = Side.SELL if pos.net > 0 else Side.BUY
            try:
                await self._adapter.place_order(
                    asset=sym,
                    side=side,
                    price=0.0,
                    qty=abs(pos.net),
                    order_type=OrderType.MARKET,
                )
            except Exception:
                continue

    def reset_kill_switch(self) -> None:
        # WHY: 테스트·재시도용. 실전에서는 거의 호출하지 않는다.
        self._kill_switch = False
