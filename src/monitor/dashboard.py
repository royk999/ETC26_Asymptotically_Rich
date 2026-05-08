"""실시간 터미널 대시보드 (rich 기반).

자산별 호가/포지션/PnL, 전략별 PnL, 최근 fill, 리스크 상태를 한 화면에.
WHY: 8시간 대회 중 가장 많이 보는 화면 → 한 눈에 이상 징후를 찾을 수 있어야 함.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from src.core.order_book import OrderBookStore
from src.core.position_tracker import PositionTracker
from src.core.risk_guard import RiskGuard
from src.exchange.adapter import Side
from src.monitor.logger import EventLogger


class Dashboard:
    """rich 기반 실시간 대시보드. asyncio 태스크로 동작."""

    def __init__(
        self,
        books: OrderBookStore,
        positions: PositionTracker,
        risk: RiskGuard,
        logger: EventLogger,
        refresh_ms: int = 200,
    ) -> None:
        self._books = books
        self._positions = positions
        self._risk = risk
        self._logger = logger
        self._refresh_s = refresh_ms / 1000.0

        self._console = Console()
        self._task: asyncio.Task[Any] | None = None
        self._stop = False
        self._start_time = time.time()

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        try:
            with Live(
                self._render(),
                console=self._console,
                refresh_per_second=max(1, int(1.0 / self._refresh_s)),
                screen=False,
            ) as live:
                while not self._stop:
                    live.update(self._render())
                    await asyncio.sleep(self._refresh_s)
        except asyncio.CancelledError:
            pass

    # ---------------- 렌더 ----------------
    def _render(self) -> Group:
        return Group(
            self._render_assets(),
            self._render_pnl(),
            self._render_fills(),
            self._render_risk(),
        )

    def _render_assets(self) -> Panel:
        t = Table(show_header=True, header_style="bold cyan")
        t.add_column("Asset", style="bold")
        t.add_column("Bid")
        t.add_column("Ask")
        t.add_column("Mid")
        t.add_column("Spread")
        t.add_column("Pos")
        t.add_column("Avg")
        t.add_column("uPnL")
        marks = self._books.marks()
        for sym, book in self._books.all().items():
            pos = self._positions.get(sym)
            mark = marks.get(sym)
            upnl = pos.unrealized(mark) if mark is not None else 0.0
            bb_str = f"{book.best_bid.price:.2f}x{book.best_bid.qty}" if book.best_bid else "-"
            ba_str = f"{book.best_ask.price:.2f}x{book.best_ask.qty}" if book.best_ask else "-"
            mid_str = f"{book.mid:.2f}" if book.mid is not None else "-"
            sp_str = f"{book.spread:.2f}" if book.spread is not None else "-"
            avg_str = f"{pos.avg_entry:.2f}" if pos.net != 0 else "-"
            t.add_row(sym, bb_str, ba_str, mid_str, sp_str,
                      str(pos.net), avg_str, f"{upnl:+.2f}")
        return Panel(t, title="Assets", border_style="cyan")

    def _render_pnl(self) -> Panel:
        marks = self._books.marks()
        total = self._positions.total_pnl(marks)
        realized = self._positions.total_realized()
        unrealized = self._positions.total_unrealized(marks)
        by_tag = self._positions.pnl_by_tag()

        head = Table(show_header=True, header_style="bold magenta")
        head.add_column("Total")
        head.add_column("Realized")
        head.add_column("Unrealized")
        head.add_row(f"{total:+.2f}", f"{realized:+.2f}", f"{unrealized:+.2f}")

        tag_t = Table(show_header=True, header_style="bold magenta")
        tag_t.add_column("Strategy")
        tag_t.add_column("Realized PnL")
        if by_tag:
            for tag, val in sorted(by_tag.items()):
                tag_t.add_row(tag, f"{val:+.2f}")
        else:
            tag_t.add_row("-", "0.00")
        return Panel(Group(head, tag_t), title="PnL", border_style="magenta")

    def _render_fills(self) -> Panel:
        recent = self._logger.recent_fills()
        t = Table(show_header=True, header_style="bold green")
        t.add_column("Time")
        t.add_column("Asset")
        t.add_column("Side")
        t.add_column("Price")
        t.add_column("Qty")
        t.add_column("Done")
        for f in recent[-10:]:
            local = time.strftime("%H:%M:%S", time.localtime(f.ts))
            ms = int((f.ts % 1) * 1000)
            t.add_row(
                f"{local}.{ms:03d}",
                f.asset,
                "BUY" if f.side == Side.BUY else "SELL",
                f"{f.price:.2f}",
                str(f.qty),
                "Y" if f.is_complete else "P",
            )
        title = f"Recent fills (total {self._logger.fill_count()})"
        return Panel(t, title=title, border_style="green")

    def _render_risk(self) -> Panel:
        elapsed = time.time() - self._start_time
        rejects = self._risk.reject_counts()
        kill_label = "ON" if self._risk.kill_switch_on else "off"
        kill_color = "red bold" if self._risk.kill_switch_on else "white"
        txt = Text()
        txt.append(f"elapsed={elapsed:6.1f}s  ")
        txt.append(f"in_flight={self._risk.in_flight_count():>3}  ")
        txt.append("kill_switch=")
        txt.append(kill_label, style=kill_color)
        txt.append(f"  rejects={dict(rejects)}")
        return Panel(txt, title="Risk", border_style="yellow")
