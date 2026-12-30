"""Daily scheduler helpers for Drive sync.

Implemented by the drive workstream.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def next_run_delay(now: datetime, hour: int, tz: str) -> float:
    """Seconds from `now` (aware datetime) to the next occurrence of `hour`:00
    in timezone `tz`. If the moment today already passed, schedule tomorrow."""
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError("hour must be an integer between 0 and 23")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")

    zone = ZoneInfo(tz)
    now_utc = now.astimezone(UTC)
    local_now = now_utc.astimezone(zone)

    target_local = datetime(
        local_now.year, local_now.month, local_now.day, hour, 0, 0, tzinfo=zone
    )
    target_utc = target_local.astimezone(UTC)
    if target_utc <= now_utc:
        next_day = local_now.date() + timedelta(days=1)
        target_local = datetime(
            next_day.year, next_day.month, next_day.day, hour, 0, 0, tzinfo=zone
        )
        target_utc = target_local.astimezone(UTC)

    delay = (target_utc - now_utc).total_seconds()
    return max(0.0, delay)


async def scheduler_loop(
    stop_event: asyncio.Event,
    *,
    hour: int,
    tz: str,
    runner: Callable[[], Awaitable[None]],
) -> None:
    """Sleep until the next daily run, call `runner()` (catch & log exceptions),
    repeat until stop_event is set. Uses next_run_delay."""
    while not stop_event.is_set():
        delay = next_run_delay(datetime.now(UTC), hour, tz)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except TimeoutError:
            pass
        else:
            # stop_event was set while waiting — exit without running.
            break

        try:
            await runner()
        except Exception:
            logger.exception("Drive sync job failed")
