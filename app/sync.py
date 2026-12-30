"""Daily scheduler helpers for Drive sync.

Implemented by the drive workstream.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime


def next_run_delay(now: datetime, hour: int, tz: str) -> float:
    """Seconds from `now` (aware datetime) to the next occurrence of `hour`:00
    in timezone `tz`. If the moment today already passed, schedule tomorrow."""
    raise NotImplementedError


async def scheduler_loop(
    stop_event: asyncio.Event,
    *,
    hour: int,
    tz: str,
    runner: Callable[[], Awaitable[None]],
) -> None:
    """Sleep until the next daily run, call `runner()` (catch & log exceptions),
    repeat until stop_event is set. Uses next_run_delay."""
    raise NotImplementedError
