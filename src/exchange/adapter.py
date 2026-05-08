"""거래소 통신 추상화.

WHY: 통신 부분(이 ABC의 구현체)과 비즈니스 로직(전략·코어)을 격리.
당일 명세서를 받으면 이 클래스의 새 구현체 한 개만 작성하면 모든 전략이 그대로 동작.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import NewType

ClientOrderId = NewType("ClientOrderId", int)
ExchangeOrderId = NewType("ExchangeOrderId", int)


class Side(IntEnum):
    """매수=+1, 매도=-1. 부호로 산수에 직접 쓸 수 있게 IntEnum."""
    BUY = 1
    SELL = -1


class OrderType(IntEnum):
    LIMIT = 1
    MARKET = 2
    IOC = 3  # Immediate-or-Cancel


# ---------------- 데이터 타입 ----------------

@dataclass(frozen=True, slots=True)
class AssetSpec:
    """자산 메타. 거래소가 공시하거나 config에서 읽음."""
    symbol: str
    tick_size: float
    lot_size: int
    position_limit: int


@dataclass(frozen=True, slots=True)
class PriceLevel:
    price: float
    qty: int


@dataclass(frozen=True, slots=True)
class BookUpdate:
    """호가창 업데이트. is_snapshot=True면 전체 덮어쓰기, False면 부분 갱신."""
    asset: str
    ts: float
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    is_snapshot: bool = True


@dataclass(frozen=True, slots=True)
class TradeEvent:
    """다른 참가자들 사이의 체결 (시장 trade tape)."""
    asset: str
    ts: float
    price: float
    qty: int
    aggressor: Side


@dataclass(frozen=True, slots=True)
class FillEvent:
    """우리 주문이 체결됨."""
    asset: str
    ts: float
    client_order_id: ClientOrderId
    side: Side
    price: float
    qty: int
    is_complete: bool  # True면 잔량 0


@dataclass(frozen=True, slots=True)
class AckEvent:
    asset: str
    ts: float
    client_order_id: ClientOrderId
    exchange_order_id: ExchangeOrderId


@dataclass(frozen=True, slots=True)
class RejectEvent:
    asset: str
    ts: float
    client_order_id: ClientOrderId
    reason: str


# ---------------- 콜백 타입 ----------------

BookCB = Callable[[BookUpdate], Awaitable[None]]
TradeCB = Callable[[TradeEvent], Awaitable[None]]
FillCB = Callable[[FillEvent], Awaitable[None]]
AckCB = Callable[[AckEvent], Awaitable[None]]
RejectCB = Callable[[RejectEvent], Awaitable[None]]
TickCB = Callable[[float], Awaitable[None]]


# ---------------- 추상 클래스 ----------------

class ExchangeAdapter(ABC):
    """거래소 통신 추상화. 당일 새 구현체는 이 인터페이스만 따르면 된다."""

    # --- 생명주기 ---
    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def run(self) -> None:
        """이벤트 루프 진입. 종료(disconnect 또는 외부 cancel)까지 await."""

    # --- 콜백 등록 ---
    @abstractmethod
    def on_book_update(self, cb: BookCB) -> None: ...
    @abstractmethod
    def on_trade(self, cb: TradeCB) -> None: ...
    @abstractmethod
    def on_fill(self, cb: FillCB) -> None: ...
    @abstractmethod
    def on_ack(self, cb: AckCB) -> None: ...
    @abstractmethod
    def on_reject(self, cb: RejectCB) -> None: ...
    @abstractmethod
    def on_tick(self, cb: TickCB) -> None: ...

    # --- 주문 ---
    @abstractmethod
    async def place_order(
        self,
        asset: str,
        side: Side,
        price: float,
        qty: int,
        order_type: OrderType = OrderType.LIMIT,
    ) -> ClientOrderId:
        """주문 발행. 거래소 ack 전이라도 즉시 client_order_id를 반환해야 한다."""

    @abstractmethod
    async def cancel_order(self, client_order_id: ClientOrderId) -> None: ...

    @abstractmethod
    async def cancel_all(self, asset: str | None = None) -> None: ...

    # --- 메타 ---
    @property
    @abstractmethod
    def assets(self) -> list[AssetSpec]: ...
