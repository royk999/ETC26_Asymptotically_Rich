"""전략 추상 클래스 + Intent dataclass.

전략은 시장 이벤트를 받아 'Intent'(원하는 거래)만 반환한다.
실제 주문 발행은 Ensemble + RiskGuard의 책임이다.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from src.core.order_book import OrderBook
from src.exchange.adapter import (
    AssetSpec, BookUpdate, FillEvent, Side, TradeEvent,
)


@dataclass(frozen=True, slots=True)
class Intent:
    """전략이 표현하는 '하고 싶은 거래'. 실제 주문 발행은 하지 않는다."""
    asset: str
    side: Side
    price: float
    qty: int
    confidence: float = 1.0   # 0.0~1.0. Ensemble이 weight와 곱해 사용
    ttl_ms: int = 500         # 이 의도의 유효시간 (이후 무효화)
    tag: str = ""             # 디버깅·PnL 분리용 (예: "bond:ask")


@dataclass
class StrategyContext:
    """전략에 주입되는 읽기전용 컨텍스트. 호가창과 자산 메타에만 접근."""
    books: dict[str, OrderBook]
    assets: dict[str, AssetSpec]
    # WHY: 전략이 자기 포지션을 알아야 inventory skew 같은 신호를 만들 수 있어서 노출.
    #      읽기 전용이며 직접 수정해선 안 된다.
    positions_view: dict[str, int] = field(default_factory=dict)


class Strategy(ABC):
    """모든 전략의 베이스. 콜백은 Intent 리스트만 반환한다."""

    name: str = "unnamed"
    weight: float = 1.0

    def __init__(self, name: str, weight: float = 1.0) -> None:
        self.name = name
        self.weight = weight

    async def on_book_update(
        self, ctx: StrategyContext, evt: BookUpdate,
    ) -> list[Intent]:
        return []

    async def on_trade(
        self, ctx: StrategyContext, evt: TradeEvent,
    ) -> list[Intent]:
        return []

    async def on_fill(
        self, ctx: StrategyContext, evt: FillEvent,
    ) -> None:
        # WHY: fill은 보통 내부 상태 갱신용 (예: inventory). Intent는 반환하지 않는다.
        return None

    async def on_tick(
        self, ctx: StrategyContext, t_ms: float,
    ) -> list[Intent]:
        return []

    def reset(self) -> None:
        # 서브클래스 필요 시 오버라이드. 기본은 no-op.
        return None
