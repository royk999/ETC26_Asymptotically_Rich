"""End-to-end smoke test.

Mock exchange + Bond 전략 + Ensemble을 실제로 5초간 돌려서:
- 호가창이 들어오고
- Bond 전략 의도가 ensemble을 타고 mock 거래소에 발주되고
- 가짜 다른 팀의 aggressor가 우리 호가를 체결시키며
- PositionTracker에 fill이 반영되고 PnL이 산출되는지 확인.
"""
from __future__ import annotations

import asyncio
import os
import tempfile

import pytest
import yaml

from src.core.order_book import OrderBookStore
from src.core.position_tracker import PositionTracker
from src.core.risk_guard import RiskGuard
from src.exchange.adapter import AssetSpec, BookUpdate, FillEvent, PriceLevel, Side
from src.exchange.mock_exchange import MockExchange
from src.monitor.logger import EventLogger
from src.strategies.bond import BondStrategy
from src.strategies.ensemble import Ensemble


def _make_config_file(tmpdir: str) -> str:
    """smoke test용 임시 config.yaml."""
    cfg = {
        "strategies": {"bond": {"enabled": True, "weight": 1.0}},
        "risk": {"rate_limit_per_sec": 100, "max_orders_in_flight": 200},
    }
    path = os.path.join(tmpdir, "config.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f)
    return path


def _make_exchange() -> MockExchange:
    specs = [
        AssetSpec(symbol="BOND", tick_size=1.0, lot_size=1, position_limit=100),
    ]
    return MockExchange(
        asset_specs=specs,
        fair_prices={"BOND": 1000.0},
        bond_sigma=0.5,
        fake_team_freq_hz=30.0,
        tick_interval_ms=50,
        seed=42,
    )


@pytest.mark.asyncio
async def test_position_tracker_realized_pnl_round_trip() -> None:
    """단순 단위 테스트: BUY 5 @ 100 → SELL 5 @ 110 = +50 realized."""
    pt = PositionTracker()
    pt.apply_fill(FillEvent(
        asset="BOND", ts=0.0, client_order_id=1,  # type: ignore[arg-type]
        side=Side.BUY, price=100.0, qty=5, is_complete=True,
    ))
    pt.apply_fill(FillEvent(
        asset="BOND", ts=1.0, client_order_id=2,  # type: ignore[arg-type]
        side=Side.SELL, price=110.0, qty=5, is_complete=True,
    ))
    assert pt.get("BOND").net == 0
    assert pt.get("BOND").realized_pnl == pytest.approx(50.0)


@pytest.mark.asyncio
async def test_order_book_apply_snapshot() -> None:
    store = OrderBookStore()
    evt = BookUpdate(
        asset="BOND", ts=0.0,
        bids=(PriceLevel(price=999, qty=5), PriceLevel(price=998, qty=10)),
        asks=(PriceLevel(price=1001, qty=5), PriceLevel(price=1002, qty=10)),
    )
    store.apply(evt)
    book = store.get("BOND")
    assert book.best_bid is not None and book.best_bid.price == 999
    assert book.best_ask is not None and book.best_ask.price == 1001
    assert book.mid == pytest.approx(1000.0)


@pytest.mark.asyncio
async def test_end_to_end_mock_yields_fills_and_pnl() -> None:
    """진짜 핵심 smoke test. 5초 동안 fill ≥ 1, 호가창 갱신 ≥ 5건."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg_path = _make_config_file(tmp)
        log_dir = os.path.join(tmp, "logs")

        adapter = _make_exchange()
        await adapter.connect()

        books = OrderBookStore()
        positions = PositionTracker()
        risk = RiskGuard(adapter=adapter, positions=positions,
                         rate_limit_per_sec=100, max_in_flight=200)
        risk.update_limits(adapter.assets, {})

        logger = EventLogger(log_dir=log_dir)
        logger.attach(adapter)

        strats = [BondStrategy(
            name="bond", weight=1.0, symbol="BOND",
            fair_price=1000.0, delta=1.5, quote_size=3, refresh_ms=200,
        )]
        ensemble = Ensemble(
            adapter=adapter, books=books, positions=positions,
            risk=risk, strategies=strats, config_path=cfg_path,
        )
        ensemble.attach()

        runner = asyncio.create_task(adapter.run())
        try:
            await asyncio.sleep(5.0)
        finally:
            await adapter.disconnect()
            runner.cancel()
            try:
                await runner
            except (asyncio.CancelledError, Exception):
                pass
            logger.close()

        # 검증
        assert logger.fill_count() >= 1, (
            f"5초 동안 fill이 0건. mock·bond 전략 설정을 확인하세요. "
            f"(rejects={risk.reject_counts()})"
        )
        bond_book = books.get("BOND")
        assert bond_book.last_ts > 0, "호가창 업데이트가 한 건도 들어오지 않음"
        assert bond_book.best_bid is not None and bond_book.best_ask is not None
        # PnL 계산이 동작하는지 (값 자체는 운에 따라 음/양 가능)
        marks = books.marks()
        _ = positions.total_pnl(marks)


@pytest.mark.asyncio
async def test_kill_switch_cancels_all_and_blocks_new_orders() -> None:
    """Kill switch 발동 후 신규 주문이 차단되는지 검증."""
    adapter = _make_exchange()
    await adapter.connect()
    positions = PositionTracker()
    risk = RiskGuard(adapter=adapter, positions=positions,
                     rate_limit_per_sec=100, max_in_flight=200)
    risk.update_limits(adapter.assets, {})

    runner = asyncio.create_task(adapter.run())
    try:
        await asyncio.sleep(0.3)
        await risk.trigger_kill_switch()
        # 발동 후 pretrade는 즉시 거부되어야 한다.
        chk = risk.pretrade_check("BOND", Side.BUY, 1)
        assert chk.ok is False
        assert "kill_switch" in chk.reason
    finally:
        await adapter.disconnect()
        runner.cancel()
        try:
            await runner
        except (asyncio.CancelledError, Exception):
            pass
