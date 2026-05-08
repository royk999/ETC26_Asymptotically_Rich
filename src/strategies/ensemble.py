"""Ensemble — 전략 의도 결합 + 주문 디스패치.

각 전략의 Intent를 (asset, side)별로 가중평균해 최종 주문을 만들고
RiskGuard를 통과시킨 뒤 거래소로 발행한다.
이전에 발행한 미체결 주문은 새 목표와 다르면 cancel-replace.
config.yaml mtime을 감시해 가중치·limit hot reload.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

import yaml

from src.core.order_book import OrderBookStore
from src.core.position_tracker import PositionTracker
from src.core.risk_guard import RiskGuard
from src.exchange.adapter import (
    AssetSpec, BookUpdate, ExchangeAdapter, FillEvent, Side, TradeEvent,
)
from src.strategies.base import Intent, Strategy, StrategyContext


@dataclass
class _RestingOrder:
    cid: int
    asset: str
    side: Side
    price: float
    qty: int


class Ensemble:
    """전략 의도를 모아 최종 주문을 발행하는 오케스트레이터."""

    def __init__(
        self,
        adapter: ExchangeAdapter,
        books: OrderBookStore,
        positions: PositionTracker,
        risk: RiskGuard,
        strategies: list[Strategy],
        config_path: str,
    ) -> None:
        self._adapter = adapter
        self._books = books
        self._positions = positions
        self._risk = risk
        self._strategies = strategies
        self._config_path = config_path

        self._asset_specs: dict[str, AssetSpec] = {a.symbol: a for a in adapter.assets}
        self._resting: dict[tuple[str, Side], _RestingOrder] = {}
        self._last_config_mtime: float = 0.0
        self._reload_check_period_ms = 1000.0
        self._last_reload_check_ms: float = 0.0

    def attach(self) -> None:
        """어댑터 콜백 등록. main.py에서 한 번 호출."""
        self._adapter.on_book_update(self._on_book_update)
        self._adapter.on_trade(self._on_trade)
        self._adapter.on_fill(self._on_fill)
        self._adapter.on_tick(self._on_tick)

    # ---------------- 콜백 ----------------
    async def _on_book_update(self, evt: BookUpdate) -> None:
        self._books.apply(evt)
        ctx = self._make_ctx()
        intents: list[Intent] = []
        for s in self._strategies:
            intents.extend(await s.on_book_update(ctx, evt))
        await self._dispatch(intents)

    async def _on_trade(self, evt: TradeEvent) -> None:
        ctx = self._make_ctx()
        intents: list[Intent] = []
        for s in self._strategies:
            intents.extend(await s.on_trade(ctx, evt))
        await self._dispatch(intents)

    async def _on_fill(self, evt: FillEvent) -> None:
        self._positions.apply_fill(evt)
        self._risk.record_complete(int(evt.client_order_id))
        if evt.is_complete:
            for key, ro in list(self._resting.items()):
                if ro.cid == int(evt.client_order_id):
                    self._resting.pop(key, None)
                    break
        ctx = self._make_ctx()
        for s in self._strategies:
            await s.on_fill(ctx, evt)

    async def _on_tick(self, t_ms: float) -> None:
        if t_ms - self._last_reload_check_ms >= self._reload_check_period_ms:
            self._last_reload_check_ms = t_ms
            self._maybe_reload_config()

        ctx = self._make_ctx()
        intents: list[Intent] = []
        for s in self._strategies:
            intents.extend(await s.on_tick(ctx, t_ms))
        await self._dispatch(intents)

    # ---------------- 컨텍스트 ----------------
    def _make_ctx(self) -> StrategyContext:
        pos_view = {sym: p.net for sym, p in self._positions.all().items()}
        return StrategyContext(
            books=self._books.all(),
            assets=dict(self._asset_specs),
            positions_view=pos_view,
        )

    # ---------------- 결합 + 디스패치 ----------------
    async def _dispatch(self, intents: list[Intent]) -> None:
        if not intents:
            return

        weights: dict[str, float] = {s.name: s.weight for s in self._strategies}

        grouped: dict[tuple[str, Side], list[tuple[Intent, float]]] = {}
        for it in intents:
            sname = it.tag.split(":")[0] if it.tag else ""
            w = weights.get(sname, 1.0)
            if w <= 0.0:
                continue
            grouped.setdefault((it.asset, it.side), []).append((it, w))

        # WHY: weighted price = Σ(w·c·p) / Σ(w·c). 강한 의도 쪽 가격에 가까워진다.
        # 단순 평균은 양쪽 다 못 잡으므로 confidence 가중을 반드시 곱한다.
        # 1단계에서는 BUY/SELL net 상쇄는 하지 않는다 (MM 양쪽 호가 유지가 본질).
        targets: dict[tuple[str, Side], tuple[float, int, str]] = {}
        for key, items in grouped.items():
            total_w = sum(w * it.confidence for it, w in items)
            if total_w <= 0:
                continue
            wp = sum(w * it.confidence * it.price for it, w in items) / total_w
            wq = sum(w * it.confidence * it.qty for it, w in items) / total_w
            qty = int(round(wq))
            if qty <= 0:
                continue
            spec = self._asset_specs.get(key[0])
            if spec is not None and spec.tick_size > 0:
                wp = round(wp / spec.tick_size) * spec.tick_size
                if spec.lot_size > 1:
                    qty = max(spec.lot_size, (qty // spec.lot_size) * spec.lot_size)
            tag = items[0][0].tag.split(":")[0] if items[0][0].tag else ""
            targets[key] = (wp, qty, tag)

        # 1) 더 이상 원하지 않는 (asset, side)는 취소
        for key, ro in list(self._resting.items()):
            if key not in targets:
                try:
                    await self._adapter.cancel_order(ro.cid)
                except Exception:
                    pass
                self._resting.pop(key, None)

        # 2) 새 target 발주 (변경된 것만 cancel-replace)
        for key, (price, qty, tag) in targets.items():
            existing = self._resting.get(key)
            if existing and existing.price == price and existing.qty == qty:
                continue
            if existing:
                try:
                    await self._adapter.cancel_order(existing.cid)
                except Exception:
                    pass
                self._resting.pop(key, None)
            asset, side = key
            chk = self._risk.pretrade_check(asset, side, qty)
            if not chk.ok:
                continue
            cid = await self._adapter.place_order(asset, side, price, qty)
            self._risk.record_send(int(cid))
            self._positions.register_order_tag(int(cid), tag)
            self._resting[key] = _RestingOrder(
                cid=int(cid), asset=asset, side=side, price=price, qty=qty,
            )

    # ---------------- Hot reload ----------------
    def _maybe_reload_config(self) -> None:
        try:
            mtime = os.path.getmtime(self._config_path)
        except OSError:
            return
        if mtime == self._last_config_mtime:
            return
        self._last_config_mtime = mtime
        try:
            with open(self._config_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
        except Exception:
            return

        strats_cfg = cfg.get("strategies", {}) or {}
        for s in self._strategies:
            sub = strats_cfg.get(s.name, {}) or {}
            if "weight" in sub:
                s.weight = float(sub["weight"])

        risk_cfg = cfg.get("risk", {}) or {}
        if "rate_limit_per_sec" in risk_cfg:
            self._risk.update_rate_limit(int(risk_cfg["rate_limit_per_sec"]))
        if "max_orders_in_flight" in risk_cfg:
            self._risk.update_max_in_flight(int(risk_cfg["max_orders_in_flight"]))
        if risk_cfg.get("global_kill_switch", False):
            asyncio.create_task(self._risk.trigger_kill_switch())
        override = risk_cfg.get("position_limits_override", {}) or {}
        self._risk.update_limits(
            self._adapter.assets,
            {k: int(v) for k, v in override.items()},
        )
