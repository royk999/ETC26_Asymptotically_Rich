"""Mock exchange — 개발/테스트용 가짜 거래소.

각 자산마다 mid 가격을 시뮬레이션하고, 합성 호가창을 발행하며,
우리 미체결 주문을 가짜 다른 팀이 가끔 체결시킨다.
Bond 전략이 양의 PnL을 만드는지 로컬에서 검증할 수 있게 설계.
"""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any

from src.exchange.adapter import (
    AckCB, AckEvent, AssetSpec, BookCB, BookUpdate, ClientOrderId,
    ExchangeAdapter, ExchangeOrderId, FillCB, FillEvent, OrderType,
    PriceLevel, RejectCB, RejectEvent, Side, TickCB, TradeCB, TradeEvent,
)


@dataclass
class _Resting:
    cid: int
    asset: str
    side: Side
    price: float
    qty_remaining: int


@dataclass
class _MockAssetState:
    spec: AssetSpec
    fair_price: float
    mid: float
    sigma: float
    walk_step: float
    is_mean_reverting: bool
    resting: dict[int, _Resting] = field(default_factory=dict)


class MockExchange(ExchangeAdapter):
    """In-process 가짜 거래소. ExchangeAdapter 인터페이스의 참조 구현."""

    def __init__(
        self,
        asset_specs: list[AssetSpec],
        fair_prices: dict[str, float],
        bond_sigma: float = 0.5,
        fake_team_noise_sigma: float = 0.3,
        fake_team_freq_hz: float = 20.0,
        random_walk_step: float = 0.05,
        tick_interval_ms: int = 100,
        seed: int = 42,
    ) -> None:
        self._specs = asset_specs
        self._tick_ms = tick_interval_ms
        self._aggressor_freq = fake_team_freq_hz
        self._noise_sigma = fake_team_noise_sigma
        self._rng = random.Random(seed)

        self._book_cbs: list[BookCB] = []
        self._trade_cbs: list[TradeCB] = []
        self._fill_cbs: list[FillCB] = []
        self._ack_cbs: list[AckCB] = []
        self._reject_cbs: list[RejectCB] = []
        self._tick_cbs: list[TickCB] = []

        self._next_cid = 1000
        self._next_eid = 50000

        self._states: dict[str, _MockAssetState] = {}
        for spec in asset_specs:
            fair = fair_prices.get(spec.symbol, 100.0)
            self._states[spec.symbol] = _MockAssetState(
                spec=spec,
                fair_price=fair,
                mid=fair,
                sigma=bond_sigma if spec.symbol == "BOND" else random_walk_step * 5,
                walk_step=random_walk_step,
                is_mean_reverting=(spec.symbol == "BOND"),
            )

        self._tasks: list[asyncio.Task[Any]] = []
        self._running = False
        self._stop_event: asyncio.Event | None = None

    @property
    def assets(self) -> list[AssetSpec]:
        return list(self._specs)

    # 콜백 등록
    def on_book_update(self, cb: BookCB) -> None: self._book_cbs.append(cb)
    def on_trade(self, cb: TradeCB) -> None: self._trade_cbs.append(cb)
    def on_fill(self, cb: FillCB) -> None: self._fill_cbs.append(cb)
    def on_ack(self, cb: AckCB) -> None: self._ack_cbs.append(cb)
    def on_reject(self, cb: RejectCB) -> None: self._reject_cbs.append(cb)
    def on_tick(self, cb: TickCB) -> None: self._tick_cbs.append(cb)

    # 생명주기
    async def connect(self) -> None:
        self._running = True
        self._stop_event = asyncio.Event()

    async def disconnect(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._stop_event:
            self._stop_event.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def run(self) -> None:
        if not self._running:
            await self.connect()
        self._tasks = [
            asyncio.create_task(self._book_generator()),
            asyncio.create_task(self._aggressor_loop()),
            asyncio.create_task(self._tick_loop()),
        ]
        assert self._stop_event is not None
        await self._stop_event.wait()

    # 주문
    async def place_order(
        self,
        asset: str,
        side: Side,
        price: float,
        qty: int,
        order_type: OrderType = OrderType.LIMIT,
    ) -> ClientOrderId:
        cid_int = self._next_cid
        self._next_cid += 1
        cid = ClientOrderId(cid_int)

        if asset not in self._states:
            asyncio.create_task(self._fire_reject(asset, cid, "unknown_asset"))
            return cid

        st = self._states[asset]
        eid = ExchangeOrderId(self._next_eid)
        self._next_eid += 1
        asyncio.create_task(self._fire_ack(asset, cid, eid))

        if order_type == OrderType.MARKET:
            slip = st.sigma * (1 if side == Side.BUY else -1)
            asyncio.create_task(
                self._fire_fill(asset, cid, side, st.mid + slip, qty, True)
            )
            return cid

        # LIMIT: 합성 best bid/ask와 비교해 즉시 cross 여부 판정
        half = max(st.spec.tick_size, st.sigma * 0.7)
        synth_ask = st.mid + half
        synth_bid = st.mid - half
        cross = (side == Side.BUY and price >= synth_ask) or \
                (side == Side.SELL and price <= synth_bid)
        if cross:
            asyncio.create_task(
                self._fire_fill(asset, cid, side, price, qty, True)
            )
            return cid

        st.resting[cid_int] = _Resting(
            cid=cid_int, asset=asset, side=side, price=price, qty_remaining=qty,
        )
        return cid

    async def cancel_order(self, client_order_id: ClientOrderId) -> None:
        cid = int(client_order_id)
        for st in self._states.values():
            if cid in st.resting:
                del st.resting[cid]
                return

    async def cancel_all(self, asset: str | None = None) -> None:
        if asset is not None:
            if asset in self._states:
                self._states[asset].resting.clear()
            return
        for st in self._states.values():
            st.resting.clear()

    # ---------------- 백그라운드 ----------------
    async def _book_generator(self) -> None:
        try:
            interval = self._tick_ms / 1000.0
            while self._running:
                for sym, st in self._states.items():
                    if st.is_mean_reverting:
                        # WHY: Bond는 fair price로 평균회귀 + 가우시안 노이즈.
                        st.mid = 0.85 * st.mid + 0.15 * st.fair_price + self._rng.gauss(0, st.sigma)
                    else:
                        st.mid += self._rng.gauss(0, st.walk_step)

                    half = max(st.spec.tick_size, st.sigma * 0.7)
                    bb = self._round(st.mid - half, st.spec.tick_size)
                    ba = self._round(st.mid + half, st.spec.tick_size)
                    if ba <= bb:
                        ba = bb + st.spec.tick_size
                    bids = tuple(
                        PriceLevel(price=bb - i * st.spec.tick_size,
                                   qty=self._rng.randint(1, 10))
                        for i in range(5)
                    )
                    asks = tuple(
                        PriceLevel(price=ba + i * st.spec.tick_size,
                                   qty=self._rng.randint(1, 10))
                        for i in range(5)
                    )
                    evt = BookUpdate(asset=sym, ts=time.time(), bids=bids, asks=asks)
                    for cb in self._book_cbs:
                        await cb(evt)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass

    async def _aggressor_loop(self) -> None:
        """가짜 다른 팀이 우리 미체결을 가끔 체결시킨다."""
        try:
            period = 1.0 / max(self._aggressor_freq, 0.1)
            while self._running:
                await asyncio.sleep(period)
                for sym, st in self._states.items():
                    if not st.resting:
                        continue
                    target = self._rng.choice(list(st.resting.values()))
                    tick = st.spec.tick_size
                    distance = abs(target.price - st.mid)
                    # WHY: 거리에 따른 체결 확률. Bond ±delta 호가가 일정 빈도로 잡혀야 PnL 검증 가능.
                    if distance <= tick:
                        prob = 0.55
                    elif distance <= 3 * tick:
                        prob = 0.20
                    else:
                        prob = 0.03
                    if self._rng.random() > prob:
                        continue
                    fill_qty = self._rng.randint(1, max(1, target.qty_remaining))
                    target.qty_remaining -= fill_qty
                    complete = target.qty_remaining <= 0
                    if complete:
                        st.resting.pop(target.cid, None)
                    await self._fire_fill(
                        sym, ClientOrderId(target.cid), target.side,
                        target.price, fill_qty, complete,
                    )
                    aggr = Side.SELL if target.side == Side.BUY else Side.BUY
                    trade = TradeEvent(
                        asset=sym, ts=time.time(),
                        price=target.price, qty=fill_qty, aggressor=aggr,
                    )
                    for cb in self._trade_cbs:
                        await cb(trade)
        except asyncio.CancelledError:
            pass

    async def _tick_loop(self) -> None:
        try:
            interval = self._tick_ms / 1000.0
            while self._running:
                await asyncio.sleep(interval)
                t_ms = time.monotonic() * 1000.0
                for cb in self._tick_cbs:
                    await cb(t_ms)
        except asyncio.CancelledError:
            pass

    # ---------------- 콜백 발사 헬퍼 ----------------
    async def _fire_ack(self, asset: str, cid: ClientOrderId, eid: ExchangeOrderId) -> None:
        evt = AckEvent(asset=asset, ts=time.time(),
                       client_order_id=cid, exchange_order_id=eid)
        for cb in self._ack_cbs:
            await cb(evt)

    async def _fire_fill(
        self, asset: str, cid: ClientOrderId, side: Side,
        price: float, qty: int, complete: bool,
    ) -> None:
        evt = FillEvent(asset=asset, ts=time.time(), client_order_id=cid,
                        side=side, price=price, qty=qty, is_complete=complete)
        for cb in self._fill_cbs:
            await cb(evt)

    async def _fire_reject(self, asset: str, cid: ClientOrderId, reason: str) -> None:
        evt = RejectEvent(asset=asset, ts=time.time(),
                          client_order_id=cid, reason=reason)
        for cb in self._reject_cbs:
            await cb(evt)

    @staticmethod
    def _round(price: float, tick: float) -> float:
        return round(price / tick) * tick
