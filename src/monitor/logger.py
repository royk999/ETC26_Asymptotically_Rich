"""모든 송수신 메시지 timestamp 덤프.

JSONL 형식으로 한 이벤트당 한 줄. 당일 디버깅의 골든 소스.
WHY: 텍스트 한 줄씩 append-only면 grep/jq로 빠르게 분석 가능, 파일 손상도 last-line만.
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from dataclasses import asdict, is_dataclass
from typing import Any

from src.exchange.adapter import (
    AckEvent, BookUpdate, ExchangeAdapter, FillEvent, RejectEvent, TradeEvent,
)


class EventLogger:
    """어댑터 콜백을 포착해 JSONL로 기록."""

    def __init__(self, log_dir: str, recent_fills_window: int = 10) -> None:
        os.makedirs(log_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        self._path = os.path.join(log_dir, f"events_{ts}.jsonl")
        # WHY: line buffering으로 즉시 디스크 반영 → 크래시 시 최신 이벤트도 남음.
        self._fp = open(self._path, "a", encoding="utf-8", buffering=1)

        self._recent_fills: deque[FillEvent] = deque(maxlen=recent_fills_window)
        self._fill_count = 0
        self._reject_count = 0

    @property
    def path(self) -> str:
        return self._path

    def attach(self, adapter: ExchangeAdapter) -> None:
        adapter.on_book_update(self._on_book)
        adapter.on_trade(self._on_trade)
        adapter.on_fill(self._on_fill)
        adapter.on_ack(self._on_ack)
        adapter.on_reject(self._on_reject)

    def recent_fills(self) -> list[FillEvent]:
        return list(self._recent_fills)

    def fill_count(self) -> int:
        return self._fill_count

    def reject_count(self) -> int:
        return self._reject_count

    def close(self) -> None:
        try:
            self._fp.flush()
            self._fp.close()
        except Exception:
            pass

    # 직접 임의 이벤트 기록 (예: 'startup', 'kill_switch_triggered')
    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        self._write({"kind": kind, **payload})

    # ---------------- 콜백 ----------------
    async def _on_book(self, evt: BookUpdate) -> None:
        # WHY: book은 매우 빈번. 압축을 위해 best 1단계만 기록 (디버깅엔 충분).
        bb = evt.bids[0] if evt.bids else None
        ba = evt.asks[0] if evt.asks else None
        self._write({
            "kind": "book", "asset": evt.asset, "ts": evt.ts,
            "bb": (bb.price, bb.qty) if bb else None,
            "ba": (ba.price, ba.qty) if ba else None,
        })

    async def _on_trade(self, evt: TradeEvent) -> None:
        self._write({"kind": "trade", **self._dc(evt)})

    async def _on_fill(self, evt: FillEvent) -> None:
        self._fill_count += 1
        self._recent_fills.append(evt)
        self._write({"kind": "fill", **self._dc(evt)})

    async def _on_ack(self, evt: AckEvent) -> None:
        self._write({"kind": "ack", **self._dc(evt)})

    async def _on_reject(self, evt: RejectEvent) -> None:
        self._reject_count += 1
        self._write({"kind": "reject", **self._dc(evt)})

    # ---------------- 헬퍼 ----------------
    def _write(self, obj: dict[str, Any]) -> None:
        obj.setdefault("t_local", time.time())
        try:
            self._fp.write(json.dumps(obj, default=_json_default) + "\n")
        except Exception:
            # 로깅 실패가 본 시스템을 죽여선 안 됨.
            pass

    @staticmethod
    def _dc(evt: Any) -> dict[str, Any]:
        if is_dataclass(evt):
            return {k: _coerce(v) for k, v in asdict(evt).items()}
        return {"_repr": repr(evt)}


def _coerce(v: Any) -> Any:
    if isinstance(v, (str, int, float, bool)) or v is None:
        return v
    if isinstance(v, (list, tuple)):
        return [_coerce(x) for x in v]
    if isinstance(v, dict):
        return {k: _coerce(x) for k, x in v.items()}
    return repr(v)


def _json_default(v: Any) -> Any:
    return repr(v)
