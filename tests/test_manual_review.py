"""A pending manual review belongs to one pause on one connection."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hutch import Session, handoff
from hutch.errors import NotReady
from hutch.events import EventLog
from hutch.session import SessionState


def connected(root):
    session = Session("review", str(root), headless=True)
    session._context = SimpleNamespace(pages=[])
    return session


async def start(session, **kwargs):
    entered = asyncio.Event()
    unsubscribe = session.on_pause(lambda *_: entered.set())
    task = asyncio.create_task(session.await_human("review", screenshot=False, **kwargs))
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        unsubscribe()
    return task


@pytest.mark.asyncio
async def test_one_manual_review_owns_the_request(tmp_path):
    s = connected(tmp_path)
    first = await start(s, timeout=10)
    try:
        with pytest.raises(NotReady, match="handoff"):
            await s.await_human("other", screenshot=False, timeout=0)
        assert s.state == SessionState.PAUSED
        assert s.handoff_request["reason"] == handoff.read_request(tmp_path)["reason"] == "review"
        assert len(s.events.since(0, {"handoff"})) == 1
    finally:
        s.resume()
        await first
    assert (await s.await_human("next", screenshot=False, timeout=0))["outcome"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["setup", "report"])
async def test_reservation_includes_setup_and_report(tmp_path, stage, monkeypatch):
    s = connected(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    original = s._handoff_marks if stage == "setup" else s._handoff_report

    async def hold(*args):
        entered.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(s, original.__name__, hold)
    first = asyncio.create_task(s.await_human("review", screenshot=False, timeout=0))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        monkeypatch.setattr(s, original.__name__, original)
        with pytest.raises(NotReady, match="handoff"):
            await s.await_human("other", screenshot=False, timeout=0)
        dispatch = AsyncMock()
        monkeypatch.setattr("hutch.steps.run", dispatch)
        with pytest.raises(NotReady, match="handoff"):
            await s.do("look")
        dispatch.assert_not_awaited()
    finally:
        release.set()
        await first
    assert (await s.await_human("next", screenshot=False, timeout=0))["outcome"] == "timeout"


@pytest.mark.asyncio
async def test_resume_followed_by_pause_preserves_new_pause(tmp_path):
    s = connected(tmp_path)
    first = await start(s, timeout=0.1)
    s.resume()
    s.pause("check totals")
    assert (await first)["outcome"] == "resumed"
    assert s.state == SessionState.PAUSED and s.pause_reason == "check totals"
    assert not s._resume_event.is_set()


@pytest.mark.asyncio
async def test_old_review_cannot_resume_or_report_on_a_replacement(tmp_path):
    s = connected(tmp_path)
    first = await start(s, timeout=0.1)
    old = s.events
    old.finish("disconnected")
    s.events = EventLog(start=old.last)
    s.state = SessionState.ACTIVE
    s.pause("different task")
    result = await first
    assert result["outcome"] == "closed"
    assert s.state == SessionState.PAUSED and s.pause_reason == "different task"
    assert not s.events.since(0)
    assert s.handoff_request is None and handoff.read_request(tmp_path) is None


@pytest.mark.asyncio
async def test_handoff_cannot_preempt_unfinished_action(tmp_path, monkeypatch):
    s = connected(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        entered.set()
        await release.wait()

    monkeypatch.setattr("hutch.steps.run", hold)
    current = asyncio.create_task(s.do("look"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(NotReady, match="batch"):
            await s.await_human("review", screenshot=False, timeout=0)
        assert not s.events.since(0, {"handoff"})
    finally:
        release.set()
        await current


@pytest.mark.asyncio
async def test_preparation_must_still_belong_to_original_browser(tmp_path, monkeypatch):
    s = connected(tmp_path)

    async def disconnect(page):
        s.events.finish("disconnected")
        s.events = EventLog()

    monkeypatch.setattr(s, "_handoff_marks", disconnect)
    with pytest.raises(NotReady, match="setup"):
        await s.await_human("review", screenshot=False, timeout=0)
    assert not s.events.since(0)
    assert s.handoff_request is None and handoff.read_request(tmp_path) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [False, True])
async def test_approval_can_hand_the_page_to_a_reviewer(tmp_path, allow):
    from hutch import Pool

    async with Pool(tmp_path) as pool:
        s = await pool.create("manual", driver="playwright", headless=True, private=True)
        await s.goto('data:text/html,<title>Draft</title><button onclick="document.title=1">Confirm</button>')
        page = s._active_page()
        reviewed = []
        if allow:
            s.on_pause(lambda *_: s.resume())

        async def approve(step, element):
            result = await s.await_human("review", screenshot=False, timeout=0, stay_paused=True)
            reviewed.append(result["outcome"])
            return True  # a late yes cannot overrule a pause still in effect

        result = await s.do('click "Confirm"', before=approve, report=True)
        assert reviewed == ["resumed" if allow else "timeout"]
        assert await page.title() == ("1" if allow else "Draft")
        assert result["ok"] is allow
        assert s._approval_task is None
        if not allow:
            assert s.state == SessionState.PAUSED
            assert result["done"] == 0 and result["report"][-1]["status"] == "uncertain"
            assert result["url"] == result["title"] == result["page"] == ""
            s.resume()
        assert (await s.do("look"))["ok"]
