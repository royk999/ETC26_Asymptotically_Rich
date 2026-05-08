"""봇 진입점.

argparse → config 로드 → adapter/strategies/monitor 조립 → asyncio 이벤트 루프 시동.
Ctrl+C 시 kill switch 발동(전체 정지 + 미체결 취소 + 시장가 청산) 후 정상 종료.
"""
from __future__ import annotations

import argparse
import asyncio
import pathlib
import signal
import sys
from typing import Any

# WHY: `python src/main.py` 직접 실행 시에도 `from src.X` 흡수가 가능하도록 path 주입.
_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import yaml

from src.core.order_book import OrderBookStore
from src.core.position_tracker import PositionTracker
from src.core.risk_guard import RiskGuard
from src.exchange.adapter import AssetSpec, ExchangeAdapter
from src.exchange.mock_exchange import MockExchange
from src.monitor.dashboard import Dashboard
from src.monitor.logger import EventLogger
from src.strategies.base import Strategy
from src.strategies.bond import BondStrategy
from src.strategies.ensemble import Ensemble


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="ETC26 Asymptotically Rich bot")
    p.add_argument("--mock", action="store_true", help="Mock 거래소로 실행")
    p.add_argument("--tcp", action="store_true", help="TCP 어댑터 (당일 추가)")
    p.add_argument("--rest", action="store_true", help="REST 어댑터 (당일 추가)")
    p.add_argument("--host", type=str, default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--config", type=str, default="config.yaml")
    p.add_argument("--no-dashboard", action="store_true", help="대시보드 비활성")
    p.add_argument("--duration", type=float, default=0.0,
                   help="자동 종료까지 초 (0=무한). 테스트·smoke용.")
    return p.parse_args()


def load_config(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build_adapter(args: argparse.Namespace, cfg: dict[str, Any]) -> ExchangeAdapter:
    if args.mock or cfg.get("exchange", {}).get("type") == "mock":
        specs = [
            AssetSpec(
                symbol=a["symbol"],
                tick_size=float(a["tick_size"]),
                lot_size=int(a["lot_size"]),
                position_limit=int(a["position_limit"]),
            )
            for a in cfg.get("assets", [])
        ]
        fair = {a["symbol"]: float(a.get("fair_price", 100.0)) for a in cfg.get("assets", [])}
        mock_cfg = cfg.get("mock", {}) or {}
        ex_cfg = cfg.get("exchange", {}) or {}
        return MockExchange(
            asset_specs=specs,
            fair_prices=fair,
            bond_sigma=float(mock_cfg.get("bond_price_sigma", 0.5)),
            fake_team_noise_sigma=float(mock_cfg.get("fake_team_noise_sigma", 0.3)),
            fake_team_freq_hz=float(mock_cfg.get("fake_team_freq_hz", 20)),
            random_walk_step=float(mock_cfg.get("random_walk_step", 0.05)),
            tick_interval_ms=int(ex_cfg.get("tick_interval_ms", 100)),
            seed=int(mock_cfg.get("initial_seed", 42)),
        )

    # WHY: TCP/REST는 당일 명세서를 받고 즉시 작성한다 (인터페이스만 ABC로 고정됨).
    raise NotImplementedError(
        "TCP/REST 어댑터는 당일 명세서 수령 후 src/exchange/<contest>_adapter.py로 추가하세요."
    )


def build_strategies(cfg: dict[str, Any]) -> list[Strategy]:
    strats: list[Strategy] = []
    s_cfg = cfg.get("strategies", {}) or {}

    bond = s_cfg.get("bond", {}) or {}
    if bond.get("enabled", True):
        # BOND fair_price는 assets에서 조회.
        fair = 1000.0
        for a in cfg.get("assets", []):
            if a["symbol"] == "BOND":
                fair = float(a.get("fair_price", 1000.0))
                break
        strats.append(BondStrategy(
            name="bond",
            weight=float(bond.get("weight", 1.0)),
            symbol="BOND",
            fair_price=fair,
            delta=float(bond.get("delta", 1.5)),
            quote_size=int(bond.get("quote_size", 5)),
            refresh_ms=int(bond.get("refresh_ms", 500)),
        ))
    return strats


async def amain(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)

    adapter = build_adapter(args, cfg)
    await adapter.connect()

    books = OrderBookStore()
    positions = PositionTracker()
    risk_cfg = cfg.get("risk", {}) or {}
    risk = RiskGuard(
        adapter=adapter,
        positions=positions,
        rate_limit_per_sec=int(risk_cfg.get("rate_limit_per_sec", 45)),
        max_in_flight=int(risk_cfg.get("max_orders_in_flight", 200)),
    )
    risk.update_limits(adapter.assets, risk_cfg.get("position_limits_override", {}) or {})

    mon_cfg = cfg.get("monitor", {}) or {}
    logger = EventLogger(
        log_dir=str(mon_cfg.get("log_dir", "./logs")),
        recent_fills_window=int(mon_cfg.get("recent_fills_window", 10)),
    )
    logger.attach(adapter)
    logger.emit("startup", {"args": vars(args)})

    strategies = build_strategies(cfg)
    ensemble = Ensemble(
        adapter=adapter,
        books=books,
        positions=positions,
        risk=risk,
        strategies=strategies,
        config_path=args.config,
    )
    ensemble.attach()

    dashboard: Dashboard | None = None
    if mon_cfg.get("dashboard_enabled", True) and not args.no_dashboard:
        dashboard = Dashboard(
            books=books, positions=positions, risk=risk, logger=logger,
            refresh_ms=int(mon_cfg.get("dashboard_refresh_ms", 200)),
        )
        dashboard.start()

    # ---------------- Kill switch / 종료 ----------------
    stop_event = asyncio.Event()

    async def shutdown(reason: str) -> None:
        logger.emit("shutdown", {"reason": reason})
        await risk.trigger_kill_switch()
        # 시장가 청산이 모두 발사되도록 짧게 대기.
        await asyncio.sleep(0.5)
        if dashboard is not None:
            await dashboard.stop()
        await adapter.disconnect()
        stop_event.set()

    loop = asyncio.get_running_loop()

    def _sig_handler() -> None:
        # WHY: SIGINT / SIGTERM 어떤 신호든 같은 정리 경로로 수렴해야 안전.
        if stop_event.is_set():
            return
        loop.create_task(shutdown("signal"))

    if sys.platform == "win32":
        # WHY: Windows는 add_signal_handler 미지원 → signal.signal로 fallback.
        # 우리 핸들러를 설치하면 Python 기본 SIGINT 핸들러(KeyboardInterrupt 발생)가 대체된다.
        def _win_handler(signum: int, frame: Any) -> None:
            try:
                loop.call_soon_threadsafe(_sig_handler)
            except RuntimeError:
                pass
        signal.signal(signal.SIGINT, _win_handler)
        try:
            signal.signal(signal.SIGTERM, _win_handler)
        except (ValueError, OSError, AttributeError):
            pass
    else:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _sig_handler)
            except NotImplementedError:
                pass

    # ---------------- 실행 ----------------
    runner = asyncio.create_task(adapter.run())

    if args.duration > 0:
        async def _auto_stop() -> None:
            await asyncio.sleep(args.duration)
            await shutdown("duration_elapsed")
        asyncio.create_task(_auto_stop())

    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        await shutdown("cancelled")

    runner.cancel()
    try:
        await runner
    except (asyncio.CancelledError, Exception):
        pass

    logger.close()
    return 0


def main() -> int:
    args = parse_args()
    try:
        # Windows에서 KeyboardInterrupt를 안전하게 잡으려면 asyncio.run의 기본 처리가 필요.
        return asyncio.run(amain(args))
    except KeyboardInterrupt:
        # WHY: Windows에서는 add_signal_handler가 안 먹어서 KeyboardInterrupt가 빠져나옴.
        # 이 시점에는 이벤트 루프가 이미 종료된 상태이므로 추가 정리는 불가.
        # 다음 실행 시 stale 주문이 남아있을 수 있다는 점 유의.
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
