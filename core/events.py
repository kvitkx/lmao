"""Versioned v1 event contract shared by CLI, Web SSE, and MCP."""

import secrets
from datetime import datetime, timezone
from typing import Any, Literal

EVENT_VERSION = 1

CellState = Literal[
    "planned",
    "answering",
    "answer_ready",
    "grading",
    "graded",
    "gen_error",
    "judge_error",
    "stopped",
]

EventType = Literal[
    "run_started",
    "cell",
    "model_load",
    "model_unload",
    "warning",
    "cancel_requested",
    "run_completed",
    "run_stopped",
    "run_awaiting_review",
    "run_failed",
    "task_progress",
    "heartbeat",
]

TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {"run_completed", "run_stopped", "run_failed", "run_awaiting_review"}
)

EPHEMERAL_EVENT_TYPES: frozenset[str] = frozenset({"task_progress", "heartbeat"})

PERSISTENT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run_started",
        "cell",
        "model_load",
        "model_unload",
        "warning",
        "cancel_requested",
        *TERMINAL_EVENT_TYPES,
    }
)


def utc_now_iso(now: datetime | None = None) -> str:
    """Formats a timestamp as ISO 8601 UTC with millisecond precision."""
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def new_run_id(now: datetime | None = None) -> str:
    """Generates a sortable UTC run id: `YYYYMMDD-HHMMSS-xxxx`."""
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return f"{dt.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def make_event(
    run_id: str,
    event_type: EventType,
    *,
    seq: int | None = None,
    ts: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Builds a v1 event envelope ready for JSONL, SSE, or SQLite storage."""
    event: dict[str, Any] = {
        "v": EVENT_VERSION,
        "ts": ts if ts is not None else utc_now_iso(),
        "run_id": run_id,
        "type": event_type,
    }
    if seq is not None:
        event["seq"] = seq
    event.update(fields)
    return event
