"""호가창 관리.

각 자산의 bid/ask를 정렬된 튜플로 보관하고 best/mid/spread 조회를 제공한다.
스냅샷과 델타 양쪽을 모두 받을 수 있게 설계.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.exchange.adapter import BookUpdate, PriceLevel


@dataclass
class OrderBook:
    """단일 자산의 호가 상태."""
    symbol: str
    bids: tuple[PriceLevel, ...] = ()  # 가격 내림차순 (best가 [0])
    asks: tuple[PriceLevel, ...] = ()  # 가격 오름차순 (best가 [0])
    last_ts: float = 0.0

    def apply(self, evt: BookUpdate) -> None:
        if evt.is_snapshot:
            # WHY: 거래소가 정렬해 보낸다고 가정하지만, 안전을 위해 한 번 더 정렬.
            self.bids = tuple(sorted(evt.bids, key=lambda p: -p.price))
            self.asks = tuple(sorted(evt.asks, key=lambda p: p.price))
        else:
            self.bids = self._merge(self.bids, evt.bids, ascending=False)
            self.asks = self._merge(self.asks, evt.asks, ascending=True)
        self.last_ts = evt.ts

    @staticmethod
    def _merge(
        cur: tuple[PriceLevel, ...],
        delta: tuple[PriceLevel, ...],
        ascending: bool,
    ) -> tuple[PriceLevel, ...]:
        # WHY: 델타는 동일 가격을 덮어쓴다. qty=0이면 해당 레벨 제거.
        m: dict[float, int] = {p.price: p.qty for p in cur}
        for p in delta:
            if p.qty == 0:
                m.pop(p.price, None)
            else:
                m[p.price] = p.qty
        items = sorted(
            m.items(),
            key=(lambda x: x[0]) if ascending else (lambda x: -x[0]),
        )
        return tuple(PriceLevel(price=k, qty=v) for k, v in items)

    @property
    def best_bid(self) -> PriceLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> PriceLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid.price + self.best_ask.price) / 2.0

    @property
    def spread(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask.price - self.best_bid.price


class OrderBookStore:
    """전 자산의 OrderBook 보관소."""

    def __init__(self) -> None:
        self._books: dict[str, OrderBook] = {}

    def get(self, symbol: str) -> OrderBook:
        if symbol not in self._books:
            self._books[symbol] = OrderBook(symbol=symbol)
        return self._books[symbol]

    def apply(self, evt: BookUpdate) -> OrderBook:
        book = self.get(evt.asset)
        book.apply(evt)
        return book

    def all(self) -> dict[str, OrderBook]:
        return dict(self._books)

    def marks(self) -> dict[str, float]:
        """unrealized PnL 계산용 mark price 맵. mid 우선, 없으면 가능한 단변."""
        out: dict[str, float] = {}
        for sym, b in self._books.items():
            if b.mid is not None:
                out[sym] = b.mid
            elif b.best_bid is not None:
                out[sym] = b.best_bid.price
            elif b.best_ask is not None:
                out[sym] = b.best_ask.price
        return out
