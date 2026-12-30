"""A successful condition returns a view, never a retained remote handle."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, driver
from hutch.errors import NotReady

pytestmark = pytest.mark.asyncio


def _waiting(root):
    session = Session("wait", str(root), headless=True, capture=False)
    session._context = Mock()
    page = Mock(url="about:blank", is_closed=Mock(return_value=False))
    session._pages = [page]
    session._focus = page
    session._active_page = lambda: session._focus
    session.page_state = AsyncMock(return_value={"title": "Ready", "url": page.url})
    return session, page


@pytest.mark.parametrize("kind", ["function", "selector"])
@pytest.mark.parametrize("stage", ["wait", "view", "delivery"])
async def test_waited_view_never_comes_from_the_next_tab(tmp_path, kind, stage):
    session, page = _waiting(tmp_path)
    handle = Mock(dispose=AsyncMock())

    def replace():
        session._focus = Mock(url=page.url, is_closed=Mock(return_value=False))
        session._pages.append(session._focus)

    async def ready(*args, **kwargs):
        if stage == "wait":
            replace()
        return handle

    async def view():
        if stage == "view":
            replace()
        if stage == "delivery":
            asyncio.get_running_loop().call_soon(replace)
        return {"url": page.url, "title": "wrong tab"}

    session.page_state.side_effect = view
    page.wait_for_function = page.wait_for_selector = ready
    with pytest.raises(NotReady, match="tab"):
        if kind == "function":
            await session.wait_for_function("() => true")
        else:
            await session.wait_for("#field")
    handle.dispose.assert_awaited_once()
    if stage == "wait":
        session.page_state.assert_not_awaited()


async def test_pause_before_predicate_dispatch_keeps_the_browser_with_the_operator(tmp_path):
    session, page = _waiting(tmp_path)
    page.wait_for_function = AsyncMock(return_value=Mock(dispose=AsyncMock()))
    waiting = asyncio.create_task(session.wait_for_function("() => true"))
    asyncio.get_running_loop().call_soon(session.pause, "manual review")
    with pytest.raises(NotReady, match="paused"):
        await waiting
    page.wait_for_function.assert_not_awaited()
    session.page_state.assert_not_awaited()


@pytest.mark.parametrize("kind", ["function", "selector"])
async def test_wait_condition_never_restarts_on_a_recovered_tab(tmp_path, kind):
    session, page = _waiting(tmp_path)
    session._recover_page = AsyncMock(return_value=True)
    call = page.wait_for_function = page.wait_for_selector = AsyncMock(side_effect=driver.TARGET_CLOSED[0]())
    with pytest.raises(driver.TARGET_CLOSED):
        if kind == "function":
            await session.wait_for_function("() => true")
        else:
            await session.wait_for("#field")
    call.assert_awaited_once()
    session.page_state.assert_not_awaited()


async def test_cancellation_drains_handle_release_before_returning(tmp_path):
    session, page = _waiting(tmp_path)
    entered, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def dispose():
        entered.set()
        await release.wait()
        returned.set()

    page.wait_for_function = AsyncMock(return_value=Mock(dispose=dispose))
    before = asyncio.all_tasks()
    pending = asyncio.create_task(session.wait_for_function("() => true"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        pending.cancel()
        await asyncio.sleep(0)
        pending.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert returned.is_set()
    session.page_state.assert_not_awaited()
    assert not asyncio.all_tasks() - before


async def test_a_new_document_during_release_cannot_supply_the_view(tmp_path):
    session, page = _waiting(tmp_path)

    async def navigate():
        session._dom_generation[page] = object()

    page.wait_for_selector = AsyncMock(return_value=Mock(dispose=navigate))
    with pytest.raises(NotReady, match="document"):
        await session.wait_for("#field")
    session.page_state.assert_not_awaited()


@pytest.mark.parametrize("stage", ["condition", "view"])
async def test_disconnect_ends_a_blocked_condition_or_final_view(tmp_path, stage):
    session, page = _waiting(tmp_path)
    entered, ended = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            ended.set()

    if stage == "condition":
        page.wait_for_selector = blocked
    else:
        page.wait_for_selector = AsyncMock(return_value=None)
        session.page_state.side_effect = blocked
    before = asyncio.all_tasks()
    waiting = asyncio.create_task(session.wait_for("#absent", state="hidden", timeout=0))
    await asyncio.wait_for(entered.wait(), 2)
    session._end_stream("disconnected")
    with pytest.raises(NotReady):
        await asyncio.wait_for(waiting, 2)
    assert ended.is_set()
    assert not session._disconnect_waiters and not asyncio.all_tasks() - before


@pytest.mark.parametrize("name", ["playwright", "patchright"])
async def test_conditions_and_history_do_not_hold_handles_in_one_document(tmp_path, name):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        session = await pool.create("wait", driver=name, private=True, headless=True)
        page = session._require_page()
        await page.set_content("""<title>Ready</title><input id=field>
            <button hidden>First</button><button>Second</button>""")

        def handles():
            objects = page._impl_obj._connection._objects
            return {guid for guid, value in objects.items() if "Handle" in type(value).__name__}

        baseline = handles()
        for _ in range(3):
            for selector, state in (("#field", "visible"), ("button", "hidden"), ("#absent", "detached")):
                assert (await session.wait_for(selector, state=state, timeout=5000))["title"] == "Ready"
            result = await session.wait_for_function("() => document.getElementById('field')")
            assert result["title"] == "Ready"
            assert not handles() - baseline
            await page.evaluate("history.pushState(null, '', '#later')")
            assert (await session.go_back())["title"] == "Ready"
            assert (await session.go_forward())["url"].endswith("#later")
            assert not handles() - baseline
            await page.evaluate("history.replaceState(null, '', 'about:blank')")
