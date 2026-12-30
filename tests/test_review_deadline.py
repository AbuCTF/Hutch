"""Manual review waits must give up promptly, including during slow conditions."""

import asyncio

import pytest
from test_manual_review import connected, start

from hutch import handoff
from hutch.errors import NotReady
from hutch.session import SessionState


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["timeout", "resume", "file", "close", "cancel"])
async def test_stop_during_a_slow_condition(tmp_path, stop):
    s = connected(tmp_path)
    s._browser = object()
    entered = asyncio.Event()
    checks = []
    baseline = asyncio.all_tasks()

    async def reading(_):
        checks.append(asyncio.current_task())
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return True  # a stale answer from cleanup never wins

    owner = await start(s, until=reading, poll=0.01 if stop == "file" else 30,
                        timeout=0.1 if stop == "timeout" else 60, stay_paused=True)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if stop == "resume":
            s.resume()
        elif stop == "file":
            handoff.request_resume(tmp_path)
        elif stop == "close":
            s._on_browser_gone()
        elif stop == "cancel":
            owner.cancel()
        done, _ = await asyncio.wait({owner}, timeout=2)
        assert done == {owner}, f"{stop} left the reviewer waiting on the condition"
        if stop == "cancel":
            assert owner.cancelled()
        else:
            outcome = {"resume": "resumed", "file": "resumed", "close": "closed"}.get(stop, stop)
            assert owner.result()["outcome"] == outcome
        assert len(checks) == 1 and checks[0].done()
        assert s.handoff_request is None and handoff.read_request(tmp_path) is None
        assert not (tmp_path / handoff.RESUME_FILE).exists()
        assert not asyncio.all_tasks() - baseline
        if stop in ("cancel", "timeout"):
            assert s.state == SessionState.PAUSED
        elif stop == "close":
            assert s.state == SessionState.HIBERNATED
        else:
            assert s.state == SessionState.ACTIVE
        if stop != "close":
            end, = s.events.since(0, {"handoff_end"})
            assert end["outcome"] == ("cancelled" if stop == "cancel" else outcome)
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_browser_loss_wakes_manual_review_between_polls(tmp_path):
    s = connected(tmp_path)
    s._browser = object()
    owner = await start(s, timeout=60, poll=30)
    try:
        s._on_browser_gone()
        done, _ = await asyncio.wait({owner}, timeout=2)
        assert done and owner.result()["outcome"] == "closed"
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_keep_review_until_cancelled_condition_has_drained(tmp_path):
    s = connected(tmp_path)
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    jobs = []

    async def reading(_):
        jobs.append(asyncio.current_task())
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()
            raise RuntimeError("ignored late failure")

    owner = await start(s, until=reading, timeout=60)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        owner.cancel()
        await asyncio.wait_for(cleanup.wait(), 2)
        owner.cancel()
        await asyncio.sleep(0)
        assert not owner.done()
        with pytest.raises(NotReady, match="handoff"):
            await s.await_human("new", screenshot=False, timeout=0)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(owner, *jobs, return_exceptions=True), 2)
    assert owner.cancelled() and jobs[0].done()
    assert s.state == SessionState.ACTIVE
    end, = s.events.since(0, {"handoff_end"})
    assert end["outcome"] == "cancelled" and "ignored" not in str(end)
    assert handoff.read_request(tmp_path) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [{"timeout": None}, {"timeout": float("nan")}, {"poll": "1"}, {"poll": -1}])
async def test_invalid_limits_rejected_before_publishing(tmp_path, kw):
    s = connected(tmp_path)
    with pytest.raises(ValueError):
        await s.await_human("review", screenshot=False, **{"timeout": 0, **kw})
    assert not s.events.since(0)
    assert s.state == SessionState.ACTIVE
    assert handoff.read_request(tmp_path) is None


@pytest.mark.asyncio
async def test_cancellation_during_reporting_is_visible(tmp_path, monkeypatch):
    s = connected(tmp_path)
    entered = asyncio.Event()

    async def report(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(s, "_handoff_report", report)
    owner = asyncio.create_task(s.await_human("review", screenshot=False, timeout=0))
    await asyncio.wait_for(entered.wait(), 2)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    end, = s.events.since(0, {"handoff_end"})
    assert end["outcome"] == "cancelled"
    latest = await s.observations(types={"handoff_end"})
    assert latest.items[-1].state == "cancelled"
    assert handoff.read_request(tmp_path) is None
