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


@pytest.mark.asyncio
async def test_target_lifecycle_correlates_without_legacy_eviction(tmp_path):
    from hutch import Pool

    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("lifecycle", private=True, driver="playwright", headless=True)
        start = await s.observations()
        page = await s._context.new_page()
        await s._target_jobs[page]
        target = await s.target_id(page)
        s._setup_page(page)  # duplicate enumeration of an already announced page
        await page.goto("data:text/html,<iframe srcdoc='hello'></iframe>")
        await page.evaluate("document.querySelector('iframe').remove()")
        await page.close()
        result = await s.observations(after=start.cursor)
        rows = [e for e in result.items if e.target_id == target]
        assert [e.type for e in rows].count("target_opened") == 1
        assert rows[0].type == "target_opened" and rows[-1].type == "target_closed"
        assert [e.type for e in rows].count("target_closed") == 1
        assert {"frame_attached", "frame_navigated", "frame_detached"} <= {e.type for e in rows}
        assert [e.state for e in rows if e.type == "navigation"] == ["navigated", "loaded"]
        assert not s.events.since(start.cursor, {"target_opened", "target_closed", "navigation"})
        assert target != await s.target_id()


@pytest.mark.asyncio
async def test_late_target_and_callbacks_cannot_enter_new_stream(tmp_path):
    from unittest.mock import AsyncMock, Mock

    s = Session("fake", str(tmp_path / "profile"))
    page = Mock()
    page.is_closed.return_value = False
    page.url = "about:blank"
    s._pages = [page]
    s._context = page.context
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed_target(page):
        started.set()
        await release.wait()
        return "old"

    s.target_id = AsyncMock(side_effect=delayed_target)
    s._setup_page(page)
    s._setup_page(page)
    callbacks = {name: fn for (name, fn), _ in page.on.call_args_list}
    assert len(callbacks) == page.on.call_count
    await asyncio.wait_for(started.wait(), 3)
    old = s.events
    old.finish("disconnected")
    s.events = EventLog()
    release.set()
    await s._target_jobs[page]
    callbacks["crash"](page)
    callbacks["close"](page)
    assert page not in s._target_ids and not (await s.observations()).items


@pytest.mark.asyncio
async def test_legacy_guards_survive_metadata_overflow():
    log = EventLog()
    log.emit("filechooser", tab=1)
    for _ in range(1000):
        log._record("navigation")
    assert log.since()[0]["type"] == "filechooser"
    assert (await log.read()).missed == 501


@pytest.mark.asyncio
async def test_websocket_frames_stay_out_of_replay_and_old_callbacks_are_inert(tmp_path):
    from unittest.mock import Mock

    s = Session("fake", str(tmp_path / "profile"))
    page, ws = Mock(), Mock()
    page.url = "about:blank"
    ws.url = "ws://localhost/fixture"
    s._target_ids[page] = "local"
    s._track_websockets(page)
    created = page.on.call_args.args[1]
    created(ws)
    handlers = {name: fn for (name, fn), _ in ws.on.call_args_list}
    handlers["framereceived"]("private content")
    handlers["close"](ws)
    events = (await s.observations()).items
    assert [(e.type, e.state, e.target_id) for e in events] == [
        ("websocket", "opened", "local"), ("websocket", "closed", "local")]
    assert "private content" not in repr(events)
    s.events.finish("disconnected")
    s.events = EventLog()
    created(ws)
    handlers["framereceived"]("stale")
    assert len(s.websocket_log()) == 1 and s.websocket_log()[0]["frame_count"] == 1
    assert not (await s.observations()).items


@pytest.mark.asyncio
async def test_real_websocket_close_after_open_without_polling(tmp_path):
    from aiohttp import web

    from hutch import Pool

    async def echo(request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_str("synthetic")
        await socket.close()
        return socket

    app = web.Application()
    app.router.add_get("/ws", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
            s = await pool.create("socket", private=True, driver="playwright", headless=True)
            target = await s.target_id()
            start = await s.observations()
            await s.evaluate(f"""() => new Promise((resolve, reject) => {{
                const ws = new WebSocket('ws://127.0.0.1:{port}/ws');
                ws.onerror = () => reject(Error('fixture socket failed'));
                ws.onclose = () => resolve(true);
            }})""")
            batch = await s.observations(after=start.cursor, types=["websocket"], timeout=5)
            rows = batch.items
            if len(rows) == 1:
                rows += (await s.observations(after=batch.cursor, types=["websocket"], timeout=5)).items
            assert [(r.target_id, r.state) for r in rows] == [(target, "opened"), (target, "closed")]
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [True, False])
@pytest.mark.parametrize("legacy", [True, False])
async def test_cancellation_wins_over_same_turn_delivery(cancel_first, legacy):
    log = EventLog()
    pending = asyncio.create_task(log.wait(timeout=5) if legacy else log.read(timeout=5))
    await asyncio.sleep(0)
    assert len(log._waiters) == 1
    if cancel_first:
        pending.cancel()
    log.emit("dialog")
    if not cancel_first:
        pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not log._waiters
    assert (await log.read()).items[0].type == "dialog"


@pytest.mark.asyncio
async def test_cursor_reads_only_the_unseen_tail():
    from collections import deque

    visits = []

    class Counted(deque):
        def __iter__(self):
            for row in super().__iter__():
                visits.append(row.seq)
                yield row

        def __reversed__(self):
            for row in super().__reversed__():
                visits.append(row.seq)
                yield row

    log = EventLog(start=93)
    log._observations = Counted(maxlen=500)
    for _ in range(501):
        log._record("navigation")
    assert not (await log.read(after=log.last)).items
    assert not visits
    cursor = log.last
    for kind in ("popup", "navigation", "popup"):
        log.emit(kind)
    result = await log.read(after=cursor, types=["popup"])
    assert [e.seq for e in result.items] == [cursor + 1, cursor + 3]
    assert len(visits) <= 3


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [0, 1, 4, 500])
async def test_replay_matches_reference_for_every_cursor(capacity):
    log = EventLog(start=12, maxlen=capacity)
    for i in range(25):
        log._record("dialog" if i % 2 else "popup")
    for cursor in [0, *range(12, log.last + 1)]:
        for types in [None, [], ["popup"], ["download"]]:
            result = await log.read(after=cursor, types=types)
            expected = tuple(row for row in log._observations
                             if row.seq > cursor and (not types or row.type in types))
            assert result.items == expected
            assert result.cursor == log.last
            assert result.missed == max(0, log.last - capacity - max(cursor, 12))


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["match", "overflow", "clear", "disconnect"])
async def test_filtered_reader_stays_asleep_until_relevant_change(release):
    log = EventLog(start=80, maxlen=2)
    reader = asyncio.create_task(log.read(types=["download"], timeout=10))
    try:
        await asyncio.sleep(0)
        future, = log._waiters
        log._record("navigation")
        log._record("navigation")
        assert not future.done()
        if release == "match":
            log.emit("download")
        elif release == "overflow":
            log._record("navigation")
        elif release == "clear":
            log.clear()
        else:
            log.finish("disconnected")
        assert future.done()
        batch = await asyncio.wait_for(reader, 2)
        assert batch.cursor == log.last
        assert batch.missed == {"match": 1, "overflow": 1, "clear": 2, "disconnect": 0}[release]
        assert [row.type for row in batch.items] == (["download"] if release == "match" else [])
        assert batch.terminal == ("disconnected" if release == "disconnect" else None)
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    assert not log._waiters


@pytest.mark.asyncio
async def test_filter_loss_is_relative_to_each_waiting_cursor():
    log = EventLog(maxlen=2)
    log.emit("dialog")
    older, newer = [asyncio.create_task(log.read(after=i, types=["popup"], timeout=10)) for i in (0, 1)]
    try:
        await asyncio.sleep(0)
        log.emit("dialog")
        log.emit("dialog")
        assert (await asyncio.wait_for(older, 2)).missed == 1
        assert not newer.done()
        log.emit("popup")
        batch = await asyncio.wait_for(newer, 2)
        assert batch.missed == 1 and batch.items[0].seq == 4
    finally:
        for reader in (older, newer):
            reader.cancel()
        await asyncio.gather(older, newer, return_exceptions=True)
    assert not log._waiters


@pytest.mark.asyncio
async def test_repeated_unmatched_burst_skips_scans_until_a_new_subscription():
    class Waiters(dict):
        scans = 0

        def items(self):
            self.scans += 1
            return super().items()

    log = EventLog()
    log._waiters = Waiters()
    download = asyncio.create_task(log.read(types=["download"], timeout=10))
    await asyncio.sleep(0)
    for _ in range(100):
        log._record("navigation")
    scans = log._waiters.scans
    navigation = asyncio.create_task(log.read(after=100, types=["navigation"], timeout=10))
    await asyncio.sleep(0)
    log._record("navigation")
    try:
        result = await asyncio.wait_for(navigation, 2)
    finally:
        log.finish("closed")
        closed = await download
    assert result.items[0].seq == 101 and closed.terminal == "closed"
    assert scans <= 1 and not log._waiters
