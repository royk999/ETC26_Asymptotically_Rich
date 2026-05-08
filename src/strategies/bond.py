"""Bond fair-price ± delta 전략.

Bond는 공시된 fair price(예: $1000)를 중심으로 평균회귀하는 자산.
- fair - delta 가격에 BUY (싸게 사고)
- fair + delta 가격에 SELL (비싸게 팔고)
- 한쪽이 체결되면 반대편 호가는 그대로 유지하여 round-trip을 노린다.

WHY 호가 재제출 주기: 우리 호가가 너무 오래 떠 있으면 stale. 너무 자주 갈아끼우면
거래소 rate limit 압박 + 큐 우선순위 손실. 기본 500ms는 균형점.
"""
from __future__ import annotations

from src.core.order_book import OrderBook
from src.exchange.adapter import BookUpdate, Side
from src.strategies.base import Intent, Strategy, StrategyContext


class BondStrategy(Strategy):
    """Fair price 기준으로 양쪽에 호가를 거는 단순 평균회귀 전략."""

    def __init__(
        self,
        name: str = "bond",
        weight: float = 1.0,
        symbol: str = "BOND",
        fair_price: float = 1000.0,
        delta: float = 1.5,
        quote_size: int = 5,
        refresh_ms: int = 500,
    ) -> None:
        super().__init__(name=name, weight=weight)
        self.symbol = symbol
        self.fair_price = fair_price
        self.delta = delta
        self.quote_size = quote_size
        self.refresh_ms = refresh_ms

        self._last_emit_ms: float = -1e18

    async def on_book_update(
        self, ctx: StrategyContext, evt: BookUpdate,
    ) -> list[Intent]:
        if evt.asset != self.symbol:
            return []
        return self._build_intents(ctx)

    async def on_tick(
        self, ctx: StrategyContext, t_ms: float,
    ) -> list[Intent]:
        # WHY: 시장이 잠잠하면 book_update가 드물 수 있어 tick으로도 갱신.
        if t_ms - self._last_emit_ms < self.refresh_ms:
            return []
        self._last_emit_ms = t_ms
        return self._build_intents(ctx)

    def _build_intents(self, ctx: StrategyContext) -> list[Intent]:
        book: OrderBook | None = ctx.books.get(self.symbol)
        if book is None:
            return []

        spec = ctx.assets.get(self.symbol)
        tick = spec.tick_size if spec else 1.0

        bid_price = self._round_to_tick(self.fair_price - self.delta, tick)
        ask_price = self._round_to_tick(self.fair_price + self.delta, tick)

        # WHY: 자기 매수 호가가 시장 best ask보다 높으면 즉시 체결 → 의도와 다른 가격에 fill.
        #      안전을 위해 best ask보다 낮게, best bid보다 높게로 클램프.
        if book.best_ask is not None:
            bid_price = min(bid_price, book.best_ask.price - tick)
        if book.best_bid is not None:
            ask_price = max(ask_price, book.best_bid.price + tick)

        # 인벤토리 스큐: 롱 포지션이면 매수 신호 약화, 매도 신호 강화 (간단 버전).
        cur_pos = ctx.positions_view.get(self.symbol, 0)
        buy_conf = max(0.1, 1.0 - max(0.0, cur_pos) / 50.0)
        sell_conf = max(0.1, 1.0 - max(0.0, -cur_pos) / 50.0)

        return [
            Intent(
                asset=self.symbol, side=Side.BUY, price=bid_price,
                qty=self.quote_size, confidence=buy_conf,
                ttl_ms=self.refresh_ms * 2, tag=f"{self.name}:bid",
            ),
            Intent(
                asset=self.symbol, side=Side.SELL, price=ask_price,
                qty=self.quote_size, confidence=sell_conf,
                ttl_ms=self.refresh_ms * 2, tag=f"{self.name}:ask",
            ),
        ]

    @staticmethod
    def _round_to_tick(price: float, tick: float) -> float:
        return round(price / tick) * tick

    def reset(self) -> None:
        self._last_emit_ms = -1e18
