from __future__ import annotations

from collections.abc import Callable
from typing import Any

EventSink = Callable[[dict[str, Any]], None]


def emit_event(
    sink: EventSink | None,
    event_type: str,
    stage: str,
    **payload: Any,
) -> None:
    if sink is not None:
        sink({"event_type": event_type, "stage": stage, "payload": payload})
