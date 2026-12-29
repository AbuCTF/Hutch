"""Offline consumer contracts for bounded, session-local observation replay."""

import asyncio
import dataclasses
import json

import pytest

from hutch import Session, commands
from hutch.events import EventLog


@pytest.mark.asyncio
async def test_replay_detects_loss_even_if_a_filter_matches_nothing():
    log = EventLog(maxlen=2)
    for i in range(4):
        log.emit("dialog", tab=i, message="synthetic page text")
    batch = await log.read(types=["popup"], timeout=30)
    assert (batch.cursor, batch.missed, batch.items) == (4, 2, ())
    replay = await log.read(after=2, stream_id=batch.stream_id)
    assert [item.seq for item in replay.items] == [3, 4]
    assert replay.missed == 0 and replay.terminal is None
    log.clear()
    assert (await log.read(after=3)).missed == 1
    assert (await log.read(after=4)).missed == 0
    with pytest.raises(ValueError, match="stream"):
        await EventLog().read(stream_id=batch.stream_id)
    for options in ({"after": True}, {"after": -1}, {"after": 5}, {"timeout": float("nan")},
                    {"timeout": float("inf")}, {"types": "popup"}):
        with pytest.raises(ValueError):
            await log.read(**options)


@pytest.mark.asyncio
async def test_frozen_snapshot_is_independent_of_legacy_rows_and_omits_page_data(tmp_path):
    session = Session("fixture", str(tmp_path / "profile"))
    row = session.events.emit("filechooser", tab=1, url="file:///private", message="synthetic text")
    row.update(answered=True, tab=7)
    batch = await session.observations()
    event, = batch.items
    assert event.tab == 1 and event.type == "filechooser"
    assert event.observed_at > 0 and event.event_time is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.tab = 3
    public = await commands.call(session, "observations", {"after": 0})
    assert public["cursor"] == batch.cursor
    assert public["items"][0]["seq"] == event.seq
    assert "private" not in json.dumps(public) and "synthetic" not in json.dumps(public)


@pytest.mark.asyncio
async def test_waits_timeout_cancel_or_finish_once(tmp_path):
    session = Session("fixture", str(tmp_path / "profile"))
    log = session.events
    assert (await log.read(timeout=.001)).items == ()
    waits = [asyncio.create_task(log.read(types=["popup"], timeout=30)) for _ in range(30)]
    legacy = asyncio.create_task(log.wait(types={"popup"}, timeout=30))
    await asyncio.sleep(0)
    assert len(log._waiters) == 31
    for task in waits[:10]:
        task.cancel()
    log.emit("dialog", tab=0)
    await asyncio.gather(session.close(), session.close())
    results = await asyncio.wait_for(asyncio.gather(*waits, legacy, return_exceptions=True), 2)
    assert all(isinstance(result, asyncio.CancelledError) for result in results[:10])
    assert all(result.terminal == "closed" and result.items == () for result in results[10:-1])
    assert results[-1] == [] and not log._waiters
    last = log.last
    log.emit("popup", tab=1)
    assert log.last == last
    assert (await log.read(after=last, timeout=30)).terminal == "closed"


@pytest.mark.asyncio
async def test_new_events_after_wait_and_lagging_reader_do_not_block_producer():
    log = EventLog(maxlen=4)
    pending = asyncio.create_task(log.read(types=["popup"], timeout=3))
    await asyncio.sleep(0)
    log.emit("dialog")
    log.emit("popup", tab=0)
    batch = await pending
    assert batch.cursor == 2 and batch.items[0].type == "popup"
    for _ in range(1000):
        log.emit("dialog")
    slow = await log.read(after=batch.cursor)
    assert slow.missed == 996 and len(slow.items) == 4 and not log._waiters


@pytest.mark.asyncio
async def test_zero_retention_reports_gap_and_no_mutable_payload():
    log = EventLog(maxlen=0)
    log.emit("dialog")
    result = await log.read()
    assert result.missed == 1 and result.items == ()
    log = EventLog()
    log.emit("auth", state={"unexpected": []})
    assert (await log.read()).items[0].state is None


@pytest.mark.asyncio
async def test_shutdown_during_wait_does_not_cross_connection(tmp_path):
    from hutch import Pool

    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        session = await pool.create("worker", private=True, driver="playwright", headless=True)
        first = await session.observations()
        waiting = asyncio.create_task(session.observations(after=first.cursor, types=["dialog"], timeout=30))
        await asyncio.sleep(0)
        await session.close()
        assert (await waiting).terminal == "closed"
        again = await pool.get("worker", launch=True)
        second = await again.observations()
        assert first.stream_id != second.stream_id and second.terminal is None
        with pytest.raises(ValueError, match="stream"):
            await again.observations(after=first.cursor, stream_id=first.stream_id)


@pytest.mark.asyncio
async def test_new_stream_never_reports_previous_connection_as_lost():
    log = EventLog(start=37)
    log.emit("dialog")
    batch = await log.read()
    assert batch.missed == 0 and batch.cursor == 38
    with pytest.raises(ValueError, match="cursor"):
        await log.read(after=36)
