"""Pool startup and shutdown while independent jobs arrive together."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady, UsageError


@pytest.fixture
def drivers(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    started = []

    async def start():
        driver = Mock(stop=AsyncMock())
        started.append(driver)
        entered.set()
        await release.wait()
        return driver

    monkeypatch.setattr("hutch.pool._driver.async_playwright", lambda name: lambda: Mock(start=start))
    return entered, release, started


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [False, True])
async def test_burst_waits_for_one_driver(tmp_path, drivers, other):
    entered, release, started = drivers
    p = Pool(tmp_path)
    if other:
        release.set()
        await p.start()
        entered.clear()
        release.clear()

    async def acquire():
        if other:
            return await p._driver_for(Mock(driver="patchright"))
        await p.start()
        return p._playwright

    tasks = [asyncio.create_task(acquire()) for _ in range(4)]
    await asyncio.wait_for(entered.wait(), 2)
    early = sum(t.done() for t in tasks)
    tasks[0].cancel()
    release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    await p.stop()
    assert early == 0 and tasks[0].cancelled()
    assert results[1:] == [started[-1]] * 3
    assert len(started) == 1 + other
    for driver in started:
        driver.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_start_is_retryable(tmp_path, monkeypatch):
    driver = Mock(stop=AsyncMock())
    start = AsyncMock(side_effect=[RuntimeError("unavailable"), driver])
    monkeypatch.setattr("hutch.pool._driver.async_playwright", lambda name: lambda: Mock(start=start))
    p = Pool(tmp_path)
    with pytest.raises(RuntimeError, match="unavailable"):
        await p.start()
    await p.start()
    await p.stop()
    driver.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_owns_startup_even_if_only_caller_cancels(tmp_path, drivers):
    entered, release, started = drivers
    p = Pool(tmp_path)
    task = asyncio.create_task(p.start())
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    shutdown = asyncio.create_task(p.stop())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(shutdown, p.stop())
    started[0].stop.assert_awaited_once()
    await p.start()
    await p.stop()
    assert len(started) == 2


@pytest.mark.asyncio
async def test_stop_waits_for_accepted_launch_and_blocks_duplicates(tmp_path, drivers, monkeypatch):
    _, release, started = drivers
    release.set()
    entered, finish = asyncio.Event(), asyncio.Event()

    async def launch(session, driver):
        entered.set()
        await finish.wait()

    close = AsyncMock()
    monkeypatch.setattr(Session, "launch", launch)
    monkeypatch.setattr(Session, "close", close)
    p = Pool(tmp_path)
    await p.start()
    task = asyncio.create_task(p.create("first", driver="playwright"))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        with pytest.raises(UsageError):
            await p.create("first", launch=False)
        shutdown = asyncio.create_task(p.stop())
        await asyncio.sleep(0)
        with pytest.raises(NotReady):
            await p.create("late", driver="playwright")
        shutdown.cancel()
        await asyncio.gather(shutdown, return_exceptions=True)
        assert not started[0].stop.called
    finally:
        finish.set()
        await task
        await asyncio.gather(p.stop(), p.stop())
    close.assert_awaited_once()
    started[0].stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_create_drains_unpublished_session(tmp_path, drivers, monkeypatch):
    _, release, started = drivers
    release.set()
    connected, finish = asyncio.Event(), asyncio.Event()
    closed = []

    async def launch(session, driver):
        connected.set()
        await finish.wait()

    async def close(session):
        assert not started[0].stop.called
        closed.append(session.name)

    monkeypatch.setattr(Session, "launch", launch)
    monkeypatch.setattr(Session, "close", close)
    p = Pool(tmp_path)
    await p.start()
    task = asyncio.create_task(p.create("job", driver="playwright"))
    await asyncio.wait_for(connected.wait(), 2)
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert "job" not in p
        with pytest.raises(UsageError):
            await p.create("job", launch=False)
    finally:
        finish.set()
        await asyncio.wait_for(p.stop(), 3)
    assert closed == ["job"]
    started[0].stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_context_entry_closes_driver(tmp_path, drivers):
    entered, release, started = drivers
    p = Pool(tmp_path)

    async def job():
        async with p:
            pytest.fail("cancelled task entered the pool")

    caller = asyncio.create_task(job())
    await asyncio.wait_for(entered.wait(), 2)
    caller.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(caller, 2)
    started[0].stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_cancel_after_real_connection_leaves_no_browser(tmp_path, monkeypatch):
    connected, finish = asyncio.Event(), asyncio.Event()
    sessions = []
    launch = Session.launch

    async def delayed(session, driver):
        await launch(session, driver)
        sessions.append(session)
        connected.set()
        await finish.wait()

    monkeypatch.setattr(Session, "launch", delayed)
    async with Pool(tmp_path) as p:
        caller = asyncio.create_task(p.create("cancelled", driver="playwright", headless=True, private=True))
        try:
            await asyncio.wait_for(connected.wait(), 45)
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        finally:
            finish.set()
            await asyncio.gather(caller, return_exceptions=True)
    session, = sessions
    assert not session.is_alive and not session.running and session.events.terminal
    assert not p.list()


@pytest.mark.asyncio
async def test_launch_failure_allows_immediate_retry(tmp_path, drivers, monkeypatch):
    _, release, _ = drivers
    release.set()
    launch = AsyncMock(side_effect=[RuntimeError("launch failed"), None])
    monkeypatch.setattr(Session, "launch", launch)
    async with Pool(tmp_path, max_sessions=1) as p:
        with pytest.raises(RuntimeError, match="launch failed"):
            await p.create("retry", driver="playwright")
        assert (await p.create("retry", driver="playwright")).name == "retry"
    assert launch.await_count == 2


@pytest.mark.asyncio
async def test_discard_failure_is_visible_after_driver_stop(tmp_path, drivers, monkeypatch):
    _, release, started = drivers
    release.set()
    monkeypatch.setattr(Session, "launch", AsyncMock(side_effect=RuntimeError("launch failed")))
    monkeypatch.setattr(Session, "close", AsyncMock(side_effect=RuntimeError("private details")))
    p = Pool(tmp_path)
    await p.start()
    with pytest.raises(RuntimeError, match="launch failed"):
        await p.create("failed", driver="playwright")
    for _ in range(2):
        with pytest.raises(NotReady, match="did not close cleanly") as error:
            await p.stop()
        assert "private details" not in str(error.value)
    started[0].stop.assert_awaited_once()
