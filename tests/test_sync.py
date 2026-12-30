"""Tests for the daily scheduler helpers."""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

import app.sync as sync
from app.sync import next_run_delay, scheduler_loop


def test_next_run_delay_before_hour_in_moscow():
    # 00:30 UTC == 03:30 Europe/Moscow; 04:00 MSK is in 30 minutes.
    now = datetime(2026, 1, 15, 0, 30, tzinfo=UTC)
    assert next_run_delay(now, 4, "Europe/Moscow") == pytest.approx(30 * 60)


def test_next_run_delay_after_hour_schedules_tomorrow():
    # 01:30 UTC == 04:30 MSK; 04:00 MSK already passed -> tomorrow 04:00 MSK.
    now = datetime(2026, 1, 15, 1, 30, tzinfo=UTC)
    assert next_run_delay(now, 4, "Europe/Moscow") == pytest.approx(23 * 3600 + 30 * 60)


def test_next_run_delay_at_exact_hour_schedules_tomorrow():
    now = datetime(2026, 1, 15, 1, 0, tzinfo=UTC)  # exactly 04:00 MSK
    assert next_run_delay(now, 4, "Europe/Moscow") == pytest.approx(24 * 3600)


def test_next_run_delay_timezone_date_rollover():
    # 23:00 UTC on Jan 14 == 02:00 MSK on Jan 15 -> 04:00 MSK in 2 hours.
    now = datetime(2026, 1, 14, 23, 0, tzinfo=UTC)
    assert next_run_delay(now, 4, "Europe/Moscow") == pytest.approx(2 * 3600)


def test_next_run_delay_accepts_now_in_other_timezone():
    now = datetime(2026, 1, 15, 3, 30, tzinfo=ZoneInfo("Europe/Moscow"))
    assert next_run_delay(now, 4, "Europe/Moscow") == pytest.approx(30 * 60)


def test_next_run_delay_midnight_and_last_hour():
    now = datetime(2026, 1, 15, 9, 0, tzinfo=UTC)  # 12:00 MSK
    assert next_run_delay(now, 0, "Europe/Moscow") == pytest.approx(12 * 3600)
    assert next_run_delay(now, 23, "Europe/Moscow") == pytest.approx(11 * 3600)


def test_next_run_delay_subsecond_precision():
    now = datetime(2026, 1, 15, 0, 59, 30, 500000, tzinfo=UTC)  # 03:59:30.5 MSK
    delay = next_run_delay(now, 4, "Europe/Moscow")
    assert delay == pytest.approx(29.5)
    assert delay >= 0.0


def test_next_run_delay_dst_spring_forward_america_new_york():
    # 2026-03-08 02:00 EST -> 03:00 EDT. Noon EST Mar 7 -> 04:00 EDT Mar 8 is 15h.
    now = datetime(2026, 3, 7, 17, 0, tzinfo=UTC)  # 12:00 EST
    assert next_run_delay(now, 4, "America/New_York") == pytest.approx(15 * 3600)


def test_next_run_delay_dst_fall_back_america_new_york():
    # 2026-11-01 02:00 EDT -> 01:00 EST. Noon EDT Oct 31 -> 04:00 EST Nov 1 is 17h.
    now = datetime(2026, 10, 31, 16, 0, tzinfo=UTC)  # 12:00 EDT
    assert next_run_delay(now, 4, "America/New_York") == pytest.approx(17 * 3600)


def test_next_run_delay_in_nonexistent_dst_hour_returns_positive_delay():
    # 02:00 does not exist on 2026-03-08 in New York; must still return a sane delay.
    now = datetime(2026, 3, 7, 12, 0, tzinfo=UTC)  # 07:00 EST Mar 7
    delay = next_run_delay(now, 2, "America/New_York")
    assert delay > 0
    target = datetime(2026, 3, 7, 12, 0, tzinfo=UTC).timestamp() + delay
    assert target > now.timestamp()
    # ~19h (07:00 EST -> resolved target), must not be 24h+ off.
    assert 18 * 3600 < delay < 20 * 3600


@pytest.mark.parametrize("hour", [-1, 24, 25, 100])
def test_next_run_delay_invalid_hour(hour):
    now = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    with pytest.raises(ValueError):
        next_run_delay(now, hour, "Europe/Moscow")


def test_next_run_delay_naive_now_rejected():
    with pytest.raises(ValueError):
        next_run_delay(datetime(2026, 1, 15, 0, 0), 4, "Europe/Moscow")


async def test_scheduler_loop_runs_runner_once_and_exits_when_stopped(monkeypatch):
    stop_event = asyncio.Event()
    calls: list[str] = []
    seen: list[tuple[int, str]] = []

    def fake_delay(now, hour, tz):
        assert now.tzinfo is not None
        seen.append((hour, tz))
        return 0.01

    async def runner():
        calls.append("run")
        stop_event.set()

    monkeypatch.setattr(sync, "next_run_delay", fake_delay)

    await asyncio.wait_for(
        scheduler_loop(stop_event, hour=4, tz="Europe/Moscow", runner=runner),
        timeout=2,
    )

    assert calls == ["run"]
    assert seen == [(4, "Europe/Moscow")]


async def test_scheduler_loop_continues_after_runner_exception(monkeypatch, caplog):
    stop_event = asyncio.Event()
    calls: list[int] = []

    async def runner():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        stop_event.set()

    monkeypatch.setattr(sync, "next_run_delay", lambda now, hour, tz: 0.005)

    with caplog.at_level(logging.ERROR, logger=sync.__name__):
        await asyncio.wait_for(
            scheduler_loop(stop_event, hour=4, tz="Europe/Moscow", runner=runner),
            timeout=2,
        )

    assert calls == [1, 2]
    assert "Drive sync job failed" in caplog.text
    assert "boom" in caplog.text


async def test_scheduler_loop_exits_immediately_when_already_stopped(monkeypatch):
    stop_event = asyncio.Event()
    stop_event.set()
    runner_calls: list[int] = []
    delay_calls: list[int] = []

    async def runner():
        runner_calls.append(1)

    monkeypatch.setattr(
        sync, "next_run_delay", lambda now, hour, tz: delay_calls.append(1) or 1.0
    )

    await asyncio.wait_for(
        scheduler_loop(stop_event, hour=4, tz="Europe/Moscow", runner=runner),
        timeout=1,
    )

    assert runner_calls == []
    assert delay_calls == []


async def test_scheduler_loop_stops_while_waiting(monkeypatch):
    stop_event = asyncio.Event()
    runner_calls: list[int] = []

    async def runner():
        runner_calls.append(1)

    monkeypatch.setattr(sync, "next_run_delay", lambda now, hour, tz: 60.0)

    task = asyncio.create_task(
        scheduler_loop(stop_event, hour=4, tz="Europe/Moscow", runner=runner)
    )
    await asyncio.sleep(0.01)
    assert not task.done()
    stop_event.set()
    await asyncio.wait_for(task, timeout=1)

    assert runner_calls == []


async def test_scheduler_loop_recomputes_delay_each_iteration(monkeypatch):
    stop_event = asyncio.Event()
    runner_calls: list[int] = []
    delay_calls: list[int] = []

    def fake_delay(now, hour, tz):
        delay_calls.append(1)
        return 0.005

    async def runner():
        runner_calls.append(1)
        if len(runner_calls) == 3:
            stop_event.set()

    monkeypatch.setattr(sync, "next_run_delay", fake_delay)

    await asyncio.wait_for(
        scheduler_loop(stop_event, hour=4, tz="Europe/Moscow", runner=runner),
        timeout=2,
    )

    assert runner_calls == [1, 1, 1]
    assert len(delay_calls) == 3
