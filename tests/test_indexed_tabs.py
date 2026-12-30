"""An index cannot release or close another caller's tab."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session, commands
from hutch import driver as drivers
from hutch.errors import NotReady, UsageError

pytestmark = pytest.mark.asyncio


def _tabs(tmp_path):
    session = Session("local", str(tmp_path), headless=True, capture=False)
    session._context = Mock(pages=[])
    session._owned = True
    for tid in ("one", "two"):
        page = Mock(context=session._context, url="about:blank", is_closed=Mock(return_value=False),
                    close=AsyncMock(), bring_to_front=AsyncMock(), title=AsyncMock(return_value=tid))
        session._pages.append(page)
        session._target_ids[page] = tid
        session._agent_pages.add(page)
        session._mine.add(page)
        session._watched.add(page)
        assert session._lease(page)
    session._focus = session._pages[0]
    session.page_state = AsyncMock(return_value={"title": "view"})
    return session, *session._pages


@pytest.mark.parametrize("method", ["release_tab", "close_page", "switch_page"])
@pytest.mark.parametrize("index", [False, True, 1.0, 0.1, b"1", "", "index", "1.0", [], -1, 2])
async def test_a_bad_index_never_selects_or_changes_a_tab(tmp_path, method, index):
    session, first, second = _tabs(tmp_path)
    error = NotReady if type(index) is int else UsageError
    with pytest.raises(error, match="index"):
        await commands.call(session, method, {"index": index})
    assert session._focus is first and session._pages == [first, second]
    assert set(session._leased) == {"one", "two"}
    for page in (first, second):
        page.bring_to_front.assert_not_called()
        page.close.assert_not_called()
    session._release_all()


async def test_release_reports_only_ownership_that_this_session_gave_up(tmp_path):
    session, first, _ = _tabs(tmp_path)
    assert session.release_tab("1") == {"released": True}
    assert session.release_tab(1) == {"released": False}
    assert session._focus is first and session._leased == {"one": first}
    assert session.release_tab() == {"released": True}
    assert session.release_tab() == {"released": False}
    assert not session._leased


@pytest.mark.parametrize("state", ["unidentified", "unclaimed", "unconfirmed", "opening"])
async def test_a_tab_without_a_confirmed_claim_is_not_closed(tmp_path, state):
    session, _, second = _tabs(tmp_path)
    session.release_tab("1")
    if state == "unidentified":
        del session._target_ids[second]
    elif state == "unclaimed":
        session._owned = session.headless = False
        session._mine.discard(second)
        session._agent_pages.discard(second)
    elif state == "unconfirmed":
        (tmp_path / "hutch_leases" / "two").write_text('{"owner":')
    else:
        session._mine.discard(second)
        session._another_opens = lambda: True
    with pytest.raises(NotReady, match="tab"):
        await session.close_page(1)
    assert await session.close_other_tabs() == {"closed": 0, "pages": 2}
    second.close.assert_not_called()
    assert "two" not in session._leased
    session._release_all()


async def test_failed_or_cancelled_close_preserves_the_live_tab(tmp_path):
    session, first, _ = _tabs(tmp_path)
    first.close.side_effect = RuntimeError("still open")
    with pytest.raises(RuntimeError, match="still open"):
        await session.close_page(0)
    assert session._focus is first and session._holder("one") == "me"
    first.close.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await session.close_page(0)
    assert session._focus is first and session._holder("one") == "me"
    session._release_all()


async def test_a_failed_prune_keeps_the_claim_on_a_live_tab(tmp_path):
    session, _, second = _tabs(tmp_path)
    second.close.side_effect = drivers.ERRORS[0]("still open")
    assert await session.close_other_tabs() == {"closed": 0, "pages": 2}
    assert session._holder("two") == "me"
    session._release_all()


async def test_closing_an_agent_tab_returns_no_view_of_an_unclaimed_one(tmp_path):
    session, first, second = _tabs(tmp_path)
    session._owned = session.headless = False
    session.release_tab(1)
    session._mine.discard(second)
    session._agent_pages.discard(second)
    assert await session.close_page() is None
    first.close.assert_awaited_once()
    second.close.assert_not_called()
    session.page_state.assert_not_awaited()
    session._release_all()


@pytest.mark.parametrize("method", ["switch_page", "close_page", "close_other_tabs"])
async def test_a_manual_pause_prevents_tab_actions(tmp_path, method):
    session, first, second = _tabs(tmp_path)
    session.pause("manual review")
    with pytest.raises(NotReady, match="paused"):
        await commands.call(session, method, {} if method == "close_other_tabs" else {"index": 1})
    assert session._focus is first
    second.bring_to_front.assert_not_called()
    second.close.assert_not_called()
    session._release_all()


async def test_pruning_stops_if_the_active_tab_changes(tmp_path):
    session, _, second = _tabs(tmp_path)
    third = Mock(is_closed=Mock(return_value=False), close=AsyncMock(), url="about:blank")
    session._pages.append(third)
    session._target_ids[third] = "three"
    assert session._lease(third)

    async def select_next():
        second.is_closed.return_value = True
        session._focus = third

    second.close.side_effect = select_next
    with pytest.raises(NotReady, match="changed"):
        await session.close_other_tabs()
    second.close.assert_awaited_once()
    third.close.assert_not_called()
    session._release_all()


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_second_session_cannot_close_a_live_peers_tab(tmp_path, driver):
    base = str(tmp_path / "profiles")
    async with Pool(base_dir=base) as one:
        owner = await one.create("pair", driver=driver, headless=True)
        await owner.goto("data:text/html,<title>First</title>")
        expected = await owner.target_id()
        async with Pool(base_dir=base) as two:
            peer = await two.get("pair", launch=True)
            await peer.goto("data:text/html,<title>Second</title>")
            number, = [entry["index"] for entry in await peer.pages() if entry["title"] == "First"]
            with pytest.raises(NotReady, match="held"):
                await peer.close_page(str(number))
            assert peer.release_tab(number) == {"released": False}
            # Deliberately sharing a named tab still doesn't transfer the other owner's lease.
            await peer.use_tab(expected)
            with pytest.raises(NotReady, match="held"):
                await peer.close_page()
            assert peer.release_tab() == {"released": True}
            assert await owner.target_id() == expected and await owner.evaluate("document.title") == "First"
            assert await peer.evaluate("document.title") == "Second"


@pytest.mark.parametrize("method", ["switch_page", "close_page", "close_other_tabs"])
async def test_teardown_never_starts_a_new_tab_action(tmp_path, method):
    session, first, second = _tabs(tmp_path)
    session._closing = True
    with pytest.raises(NotReady, match="disconnect"):
        await commands.call(session, method, {} if method == "close_other_tabs" else {"index": 1})
    assert session._focus is first
    second.bring_to_front.assert_not_called()
    second.close.assert_not_called()
    session._release_all()


@pytest.mark.parametrize("interruption", ["disconnect", "ownership", "changed_focus"])
async def test_a_close_does_not_read_from_a_different_session_or_unconfirmed_tab(tmp_path, interruption):
    session, first, second = _tabs(tmp_path)

    async def close():
        first.is_closed.return_value = True
        if interruption == "disconnect":
            session._context = Mock(pages=[])
        elif interruption == "changed_focus":
            session._focus = second
        else:
            session.release_tab(0)
            (tmp_path / "hutch_leases" / "two").write_text('{"owner":')

    first.close.side_effect = close
    assert await session.close_page() is None
    first.close.assert_awaited_once()
    session.page_state.assert_not_awaited()
    session._release_all()


async def test_default_close_does_not_fall_through_to_an_unrelated_tab(tmp_path):
    session, first, second = _tabs(tmp_path)
    session._release("one")
    (tmp_path / "hutch_leases" / "one").write_text('{"owner":')
    with pytest.raises(NotReady, match="ownership"):
        await session.close_page()
    first.close.assert_not_called()
    second.close.assert_not_called()
    assert session._focus is first
    session._release_all()


async def test_a_view_that_crosses_a_disconnect_is_withheld(tmp_path):
    session, _, _ = _tabs(tmp_path)

    async def reconnect():
        session._context = Mock(pages=[])
        return {"title": "unrelated"}

    session.page_state.side_effect = reconnect
    assert await session.close_page() is None
    session.page_state.assert_awaited_once()
    session._release_all()
