"""Durable append-only JSON journal used to survive service restarts.

Every accepted business command is written as one JSON object per line
(``JSONL``) and ``fsync``-ed before the in-memory state reports success.
Replay is deterministic because the booking domain makes no random choices:
candidates are tried in request order, slots in lexicographic code order and
the waitlist in original booking sequence.

A torn final line (process killed mid-write) is ignored on replay; any earlier
unparseable line is treated as journal corruption and raised loudly.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

# Event kinds written by the settlement (handover / driver report / finance
# batch) service.  Both domains share one append-only journal; each replay
# ignores the other domain's event kinds.
SETTLEMENT_EVENT_TYPES = frozenset(
    {"day_handed_over", "segment_reported", "batch_closed"}
)

# Event kinds written by the electric fleet scheduling service.  The booking
# replay loop ignores them; they are replayed solely by the fleet domain.
FLEET_EVENT_TYPES = frozenset(
    {
        "vehicle_registered",
        "charger_registered",
        "charger_block_registered",
        "charger_block_revoked",
        "plan_submitted",
    }
)


class Journal:
    def __init__(self, path: str) -> None:
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)

    def append(self, event: Dict[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False, sort_keys=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def read_events(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
        events: List[Dict[str, Any]] = []
        last = len(lines) - 1
        for index, raw in enumerate(lines):
            text = raw.strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError as exc:
                if index == last:
                    # A crash between the write and the fsync may leave a
                    # partial trailing record; every earlier line is durable.
                    continue
                raise RuntimeError(f"booking journal corrupted at line {index + 1}") from exc
            if not isinstance(event, dict) or "type" not in event:
                raise RuntimeError(f"booking journal line {index + 1} is not an event")
            events.append(event)
        return events
