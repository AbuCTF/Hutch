"""Only sessions without a running command are idle, even across awaits."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from hutch import daemon
from hutch.errors import NotFound

pytestmark = pytest.mark.asyncio


@pytest.fixture
def run(monkeypatch):
    # The dispatcher binds a real signature, including on Python 3.10.
    read = AsyncMock(return_value="ready")

    async def page_state():
        return await read()

    session = SimpleNamespace(page_state=page_state)
    pool = SimpleNamespace(discover=Mock(), get=AsyncMock(return_value=session), close=AsyncMock())
    activity = {}
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(daemon, "time", SimpleNamespace(monotonic=lambda: clock.now))

    async def request(name="a", **extra):
        return await daemon._dispatch(pool, {"session": name, "cmd": "page_state", **extra}, activity)

    async def sweep():
        # Run a single timer tick without changing the event loop's own clock.
        class EndOfSweep(Exception):
            pass

        tick = AsyncMock(side_effect=[None, EndOfSweep])
        with monkeypatch.context() as patch:
            patch.setattr(daemon, "asyncio", SimpleNamespace(sleep=tick))
            with pytest.raises(EndOfSweep):
                await daemon._reap_loop(pool, activity)

    return SimpleNamespace(request=request, sweep=sweep, session=session, pool=pool, clock=clock,
                           activity=activity, read=read)


@pytest.mark.parametrize("phase", ["opening", "running", "overlap"])
async def test_idle_deadline_starts_when_the_last_call_leaves(run, phase):
    await run.request()
    entered, resume = asyncio.Event(), asyncio.Event()

    async def block(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return run.session if phase == "opening" else "ready"

    method = run.pool.get if phase == "opening" else run.read
    method.side_effect = block
    run.clock.now = daemon.IDLE_REAP - 1
    pending = asyncio.create_task(run.request())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if phase == "overlap":
            assert (await run.request())["result"] == "ready"
        run.clock.now += daemon.KEEPALIVE_CAP
        await run.sweep()
        run.pool.close.assert_not_awaited()
    finally:
        resume.set()
        assert (await asyncio.wait_for(pending, 2))["result"] == "ready"
    run.clock.now += daemon.IDLE_REAP - 1
    await run.sweep()
    run.pool.close.assert_not_awaited()
    run.clock.now += 1
    await run.sweep()
    run.pool.close.assert_awaited_once_with("a")
    assert not run.activity


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_first_unsuccessful_call_still_leaves_a_reapable_session(run, error):
    run.read.side_effect = error
    with pytest.raises(error):
        await run.request()
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    run.pool.close.assert_awaited_once_with("a")
    assert not run.activity


async def test_missing_sessions_do_not_accumulate(run):
    run.pool.get.side_effect = NotFound("missing")
    for i in range(100):
        with pytest.raises(NotFound):
            await run.request(str(i))
    assert not run.activity


async def test_sweep_observes_activity_during_another_close(run):
    await run.request("a")
    await run.request("b")

    async def close(name):
        if name == "a":
            assert (await run.request("b"))["ok"]

    run.pool.close.side_effect = close
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    run.pool.close.assert_awaited_once_with("a")
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    assert run.pool.close.await_args_list == [call("a"), call("b")]


@pytest.mark.parametrize("op", ["call", "keepalive"])
async def test_idle_close_refuses_late_work_before_launch_or_dispatch(run, op):
    await run.request()
    replies = []

    async def close(name):
        replies.append(await run.request(name, op=op))

    run.pool.close.side_effect = close
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    assert len(replies) == 1
    assert not replies[0]["ok"] and replies[0]["error"].startswith("daemon_session_closing:")
    run.pool.get.assert_awaited_once()
    run.read.assert_awaited_once()
    assert not run.activity
    assert (await run.request())["ok"]


async def test_failed_close_is_tracked_until_cleanup_succeeds(run, caplog):
    await run.request("private-session")
    run.pool.close.side_effect = [OSError("private-path"), None]
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    reply = await run.request("private-session")
    assert not reply["ok"] and reply["error"].startswith("daemon_session_closing:")
    await run.sweep()
    assert run.pool.close.await_count == 2
    assert "OSError" in caplog.text
    assert "private-path" not in caplog.text and "private-session" not in caplog.text
    assert not run.activity


async def test_keepalive_still_extends_idle_time_and_expires_on_close(run):
    await run.request(op="keepalive", seconds=99999)
    await run.request()
    run.clock.now += daemon.KEEPALIVE_CAP - 1
    await run.sweep()
    run.pool.close.assert_not_awaited()
    run.clock.now += 1
    await run.sweep()
    run.pool.close.assert_awaited_once_with("a")
    assert not run.activity


async def test_unused_keepalive_expires_without_touching_any_browser(run):
    await run.request(op="keepalive", seconds=3600)
    run.clock.now += 3600
    await run.sweep()
    run.pool.close.assert_not_awaited()
    assert not run.activity


@pytest.mark.parametrize("seconds", ["nan", "inf", "bad", None])
async def test_bad_keepalive_does_not_make_sessions_permanent(run, seconds):
    await run.request()
    response = await run.request(op="keepalive", seconds=seconds)
    assert not response["ok"] and response["error"].startswith("daemon_keepalive_invalid:")
    run.clock.now += daemon.IDLE_REAP
    await run.sweep()
    run.pool.close.assert_awaited_once_with("a")
