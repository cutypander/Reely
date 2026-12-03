#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Pure-stdlib O(1)-memory Guardrail #6 JSONL event hook emitter for NBSC+."""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Optional, Sequence

HOOK_SCHEMA_VERSION = "2.0"

INTENTIONAL_DROP = "INTENTIONAL_DROP"
FROZEN_FULL = "FROZEN_FULL"
FROZEN_PARTIAL = "FROZEN_PARTIAL"
CONCEALED_DROPOUT = "CONCEALED_DROPOUT"
UNCONCEALED_FAULT = "UNCONCEALED_FAULT"

TAXONOMY_STATES = (
    INTENTIONAL_DROP,
    FROZEN_FULL,
    FROZEN_PARTIAL,
    CONCEALED_DROPOUT,
    UNCONCEALED_FAULT,
)

META_DROPOUT_INJECTED = "DROPOUT_INJECTED"
META_AUDIO_LOOKAHEAD_WINDOW = "AUDIO_LOOKAHEAD_WINDOW"
META_FRAME_META = "FRAME_META"
META_HEADER_AUDIT = "HEADER_AUDIT"

META_EVENT_TYPES = (
    META_DROPOUT_INJECTED,
    META_AUDIO_LOOKAHEAD_WINDOW,
    META_FRAME_META,
    META_HEADER_AUDIT,
)

ALL_EVENT_TYPES = TAXONOMY_STATES + META_EVENT_TYPES


def empty_taxonomy_counts() -> Dict[str, int]:
    """Return a fresh taxonomy counter dictionary with all 5 states initialized to 0."""
    return {state: 0 for state in TAXONOMY_STATES}


class EventHookEmitter:
    """Streaming JSONL event emitter maintaining constant O(1) memory."""

    def __init__(
        self,
        jsonl_path: Optional[str] = None,
        callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        *,
        append: bool = False,
    ) -> None:
        self.jsonl_path = jsonl_path
        self.callback = callback
        self.seq: int = 0
        self.taxonomy_counts: Dict[str, int] = empty_taxonomy_counts()
        self.taxonomy_unit_counts: Dict[str, int] = empty_taxonomy_counts()
        self.meta_counts: Dict[str, int] = {m: 0 for m in META_EVENT_TYPES}
        self._fp = None
        if jsonl_path:
            os.makedirs(os.path.dirname(os.path.abspath(jsonl_path)), exist_ok=True)
            self._fp = open(jsonl_path, "a" if append else "w", encoding="utf-8")

    def __enter__(self) -> "EventHookEmitter":
        return self

    def __exit__(self, _exc_type: Any, _exc_val: Any, _exc_tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Flush and close the underlying JSONL log file if open."""
        if self._fp is not None:
            self._fp.flush()
            self._fp.close()
            self._fp = None

    def emit(
        self,
        event_type: str,
        *,
        source: str,
        scene: str = "",
        run_tag: str = "",
        frame_idx: Optional[int] = None,
        region: str = "frame",
        indices: Optional[Sequence[int]] = None,
        count: int = 1,
        detail: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record one structured taxonomy or metadata event to disk and/or callback."""
        n_units = max(0, int(count))
        if event_type in TAXONOMY_STATES:
            category = "taxonomy"
            self.taxonomy_counts[event_type] += 1
            self.taxonomy_unit_counts[event_type] += n_units
        elif event_type in META_EVENT_TYPES:
            category = "meta"
            self.meta_counts[event_type] = self.meta_counts.get(event_type, 0) + 1
        else:
            raise ValueError(f"Unknown Guardrail #6 event_type: {event_type!r}")

        self.seq += 1
        record: Dict[str, Any] = {
            "schema_version": HOOK_SCHEMA_VERSION,
            "seq": self.seq,
            "category": category,
            "event_type": event_type,
            "source": str(source),
            "scene": str(scene),
            "run_tag": str(run_tag),
            "frame_idx": None if frame_idx is None else int(frame_idx),
            "region": str(region),
            "indices": [int(i) for i in indices] if indices else [],
            "count": n_units,
            "detail": dict(detail) if detail else {},
        }
        if self._fp is not None:
            self._fp.write(json.dumps(record, separators=(",", ":")) + "\n")
        if self.callback is not None:
            self.callback(record)
        return record

    def summary(self) -> Dict[str, Any]:
        """Return cumulative counts across all emitted taxonomy and metadata events."""
        return {
            "schema_version": HOOK_SCHEMA_VERSION,
            "total_events": self.seq,
            "taxonomy_counts": dict(self.taxonomy_counts),
            "taxonomy_unit_counts": dict(self.taxonomy_unit_counts),
            "meta_counts": dict(self.meta_counts),
        }
