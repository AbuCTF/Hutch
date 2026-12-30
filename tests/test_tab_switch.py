"""Tab activation is asynchronous. Commit selection only after the intended tab answers."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session
from hutch.errors import NotReady
from hutch.events import EventLog

pytestmark = pytest.mark.asyncio


def _session(path):
    s = Session("local", str(path), headless=True, capture=False)
    s._context = Mock(pages=[])
    s._owned = True
    for tid in ("wanted", "active"):
        page = Mock(is_closed=Mock(return_value=False), url="about:blank", bring_to_front=AsyncMock())
        s._pages.append(page)
        s._target_ids[page] = tid
    target, active = s._pages
    s._focus = active
    assert s._lease(active)
    s.page_state = AsyncMock(return_value={"title": "target"})
    return s, active, target


@pytest.mark.parametrize("change", ["closed", "id", "connection", "focus", "pause", "shutdown", "failure"])
async def test_no_selection_after_a_failed_or_superseded_activation(tmp_path, change):
    s, active, target = _session(tmp_path)

    async def activate():
        if change == "failure":
            raise RuntimeError("activation failed")
        if change == "closed":
            target.is_closed.return_value = True
        if change == "id":
            s._target_ids[target] = "different"
        if change == "connection":
            s.events = EventLog()
        if change == "focus":
            s._focus = None
        if change == "pause":
            s.pause("manual review")
        if change == "shutdown":
            s._closing = True

    target.bring_to_front.side_effect = activate
    with pytest.raises(RuntimeError if change == "failure" else NotReady):
        await s.switch_page(0)
    assert s._focus is (None if change == "focus" else active)
    assert s._pages == [target, active] and target not in s._mine
    assert s._holder("wanted") is None and not s._disconnect_waiters
    s.page_state.assert_not_called()
    s._release_all()


@pytest.mark.parametrize("change", ["id", "focus", "connection"])
async def test_a_late_view_cannot_confirm_a_switch_to_a_different_tab(tmp_path, change):
    s, active, target = _session(tmp_path)

    async def read():
        assert s._focus is target
        if change == "focus":
            s._focus = active
        elif change == "connection":
            s._context = Mock(pages=[])
        else:
            s._target_ids[target] = "different"
        return {"title": "unrelated"}

    s.page_state.side_effect = read
    with pytest.raises(NotReady, match="changed"):
        await s.switch_page(0)
    assert not s._disconnect_waiters
    s._release_all()


@pytest.mark.parametrize("end", ["cancel", "disconnect", "deadline"])
@pytest.mark.parametrize("prior", [False, True])
async def test_activation_is_bounded_and_reserves_only_the_intended_tab(tmp_path, end, prior):
    s, active, target = _session(tmp_path)
    if prior:
        assert s._lease(target)
    if end == "deadline":
        s.nav_timeout = 30
    entered, stop, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stall():
        entered.set()
        try:
            await stop.wait()
        finally:
            returned.set()

    target.bring_to_front.side_effect = stall
    task = asyncio.create_task(s.switch_page(0))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        holder, focus = s._holder("wanted"), s._focus
        if end == "cancel":
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        if end == "disconnect":
            s._browser = Mock()
            s._on_browser_gone()
        done, _ = await asyncio.wait({task}, timeout=2)
        assert task in done
        with pytest.raises(asyncio.CancelledError if end == "cancel" else NotReady):
            await task
        assert returned.is_set() and not s._disconnect_waiters
        assert holder == "me" and focus is active and target not in s._mine
        assert s._holder("wanted") == ("me" if prior and end != "disconnect" else None)
        s.page_state.assert_not_called()
    finally:
        stop.set()
        await asyncio.gather(task, return_exceptions=True)
        s._release_all()


async def test_unidentified_tab_cannot_be_activated(tmp_path):
    s, active, target = _session(tmp_path)
    del s._target_ids[target]
    with pytest.raises(NotReady, match="target"):
        await s.switch_page(0)
    assert s._focus is active and target not in s._mine
    target.bring_to_front.assert_not_called()
    s._release_all()


async def test_two_simultaneous_switches_do_not_publish_a_stale_selection(tmp_path):
    s, active, target = _session(tmp_path)
    entered, stop = asyncio.Event(), asyncio.Event()

    async def stall():
        entered.set()
        await stop.wait()

    target.bring_to_front.side_effect = stall
    first = asyncio.create_task(s.switch_page(0))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(NotReady, match="switch"):
            await asyncio.wait_for(s.switch_page(1), 2)
        active.bring_to_front.assert_not_called()
        assert s._focus is active
        stop.set()
        assert await first == {"title": "target"}
        assert s._focus is target and s._holder("wanted") == "me"
    finally:
        stop.set()
        await asyncio.gather(first, return_exceptions=True)
        s._release_all()


@pytest.mark.parametrize("change", ["release", "navigation"])
async def test_changing_the_tab_while_activating_is_not_success(tmp_path, change):
    s, active, target = _session(tmp_path)

    async def during():
        if change == "release":
            s.release_tab(0)
        else:
            s._dom_generation[target] = object()

    target.bring_to_front.side_effect = during
    with pytest.raises(NotReady, match="changed"):
        await s.switch_page(0)
    assert s._focus is active and s._holder("wanted") is None
    s.page_state.assert_not_called()
    s._release_all()


@pytest.mark.parametrize("record", ["damaged", "opening"])
async def test_unclear_ownership_prevents_activation(tmp_path, record):
    s, active, target = _session(tmp_path)
    if record == "damaged":
        (tmp_path / "hutch_leases" / "wanted").write_text('{"owner":')
    else:
        s._another_opens = lambda: True
    with pytest.raises(NotReady, match="tab"):
        await s.switch_page(0)
    target.bring_to_front.assert_not_called()
    assert s._focus is active and target not in s._mine
    s._release_all()


async def test_failed_activation_of_an_implicit_selection_drops_its_temporary_claim(tmp_path):
    s, _, target = _session(tmp_path)
    s._focus = target
    target.bring_to_front.side_effect = RuntimeError("activation failed")
    with pytest.raises(RuntimeError, match="activation failed"):
        await s.switch_page(0)
    assert s._holder("wanted") is None and "wanted" not in s._leased
    assert s._focus is target
    s._release_all()


async def test_a_disappearing_tab_returns_an_actionable_error(tmp_path):
    from hutch import driver

    s, active, target = _session(tmp_path)
    target.bring_to_front.side_effect = driver.ERRORS[0]("closed before dispatch")
    with pytest.raises(NotReady, match="Refresh pages"):
        await s.switch_page(0)
    assert s._focus is active and s._holder("wanted") is None
    s._release_all()


async def test_activation_and_its_followup_view_have_different_commit_points(tmp_path):
    s, _, target = _session(tmp_path)
    s.page_state.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await s.switch_page(0)
    assert s._focus is target and s._holder("wanted") == "me"
    assert not s._disconnect_waiters
    assert s._pages[-1] is target
    s._release_all()
