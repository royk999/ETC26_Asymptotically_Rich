"""포지션·평균단가·PnL 추적.

체결(FillEvent)을 받아 자산별 net position과 평균 진입가를 갱신하고,
realized PnL을 계산. unrealized는 mark price를 외부에서 받아 계산한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from src.exchange.adapter import FillEvent, Side


@dataclass
class Position:
    """단일 자산의 포지션."""
    symbol: str
    net: int = 0            # 양수=롱, 음수=숏
    avg_entry: float = 0.0  # 절대값 기준 평균 진입가
    realized_pnl: float = 0.0
    pnl_by_tag: dict[str, float] = field(default_factory=dict)  # 전략별 기여 PnL

    def apply_fill(self, side: Side, price: float, qty: int, tag: str = "") -> float:
        """체결 적용. 이번 fill로 발생한 realized PnL을 반환."""
        signed = int(side) * qty  # BUY=+qty, SELL=-qty
        new_net = self.net + signed
        delta_realized = 0.0

        same_dir = (self.net == 0) or (self.net > 0 and signed > 0) or (self.net < 0 and signed < 0)

        if same_dir:
            # WHY: 신규 진입 또는 같은 방향 추가 → 가중평균으로 진입가 갱신.
            total_cost = self.avg_entry * abs(self.net) + price * qty
            denom = max(abs(new_net), 1)
            self.avg_entry = total_cost / denom
        else:
            # 반대 방향 → 청산 발생. 청산 수량 = min(현 포지션, 신규 수량).
            close_qty = min(abs(self.net), qty)
            if self.net > 0:
                delta_realized = (price - self.avg_entry) * close_qty
            else:
                delta_realized = (self.avg_entry - price) * close_qty
            # 잔량이 반대 방향으로 더 크면 평균단가는 새 가격으로 리셋.
            if (self.net > 0 and new_net < 0) or (self.net < 0 and new_net > 0):
                self.avg_entry = price

        self.net = new_net
        if self.net == 0:
            self.avg_entry = 0.0

        self.realized_pnl += delta_realized
        if tag:
            self.pnl_by_tag[tag] = self.pnl_by_tag.get(tag, 0.0) + delta_realized
        return delta_realized

    def unrealized(self, mark_price: float) -> float:
        if self.net == 0:
            return 0.0
        if self.net > 0:
            return (mark_price - self.avg_entry) * self.net
        return (self.avg_entry - mark_price) * abs(self.net)


class PositionTracker:
    """전 자산 포지션 통합 관리."""

    def __init__(self) -> None:
        self._pos: dict[str, Position] = {}
        # WHY: Ensemble이 주문 시점에 어느 전략의 의도인지 태깅.
        # 체결 시 이 태그로 전략별 PnL을 분리해 대시보드에 보여준다.
        self._order_tag: dict[int, str] = {}

    def register_order_tag(self, client_order_id: int, tag: str) -> None:
        self._order_tag[client_order_id] = tag

    def get(self, symbol: str) -> Position:
        if symbol not in self._pos:
            self._pos[symbol] = Position(symbol=symbol)
        return self._pos[symbol]

    def all(self) -> dict[str, Position]:
        return dict(self._pos)

    def apply_fill(self, evt: FillEvent) -> float:
        tag = self._order_tag.get(int(evt.client_order_id), "")
        if evt.is_complete:
            self._order_tag.pop(int(evt.client_order_id), None)
        return self.get(evt.asset).apply_fill(evt.side, evt.price, evt.qty, tag)

    def total_realized(self) -> float:
        return sum(p.realized_pnl for p in self._pos.values())

    def total_unrealized(self, marks: dict[str, float]) -> float:
        return sum(
            p.unrealized(marks[p.symbol])
            for p in self._pos.values()
            if p.symbol in marks
        )

    def total_pnl(self, marks: dict[str, float]) -> float:
        return self.total_realized() + self.total_unrealized(marks)

    def pnl_by_tag(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for p in self._pos.values():
            for tag, val in p.pnl_by_tag.items():
                out[tag] = out.get(tag, 0.0) + val
        return out
