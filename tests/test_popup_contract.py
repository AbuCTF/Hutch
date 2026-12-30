"""Popup results belong to the opening action, even when tab order changes."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady
from hutch.events import EventLog


def _tabs(tmp_path):
    s = Session("local", str(tmp_path))
    opener = Mock(url="http://127.0.0.1/", click=AsyncMock(), is_closed=Mock(return_value=False))
    popup = Mock(url="about:blank#receipt", title=AsyncMock(return_value="Receipt"),
                 wait_for_load_state=AsyncMock(), is_closed=Mock(return_value=False))
    other = Mock(url="about:blank", is_closed=Mock(return_value=False))
    s._pages = [opener]
    s._active_page = s._require_page = lambda: opener

    def appeared(*args, **kwargs):
        s._pages.extend([popup, other])
        s._follow_popup(opener, popup)

    opener.click.side_effect = appeared
    return s, opener, popup


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["popup", "other_tab", "other_opener", "reconnect", "closed",
                                    "existing_child", "second_popup", "cancel", "standalone"])
async def test_popup_during_click_observation_never_replays_input(tmp_path, change):
    s, opener, popup = _tabs(tmp_path)
    opener.evaluate = AsyncMock(return_value=-1)
    opener.title = AsyncMock(return_value="Original")
    s._focus = opener
    s._active_page = lambda: s._focus
    s._click = AsyncMock()
    s._quick_settle = AsyncMock(return_value={})
    observed = []
    if change == "existing_child":
        opener.click.side_effect()
        await asyncio.gather(*s._popup_reports)
        s._focus = opener

    async def read(page):
        if change != "standalone" and not s._click.await_count:
            return "Before"
        observed.append(page)
        if page is opener:
            if change != "existing_child":
                s._pages.append(popup)
            if change in ("other_tab", "existing_child"):
                s._focus = popup
            else:
                s._follow_popup(opener, popup)
                await asyncio.gather(*s._popup_reports)
                if change == "other_opener":
                    s._openers[popup] = Mock()
                if change == "reconnect":
                    s.events = EventLog()
                if change == "closed":
                    opener.is_closed.return_value = True
            return "Obsolete"
        if change == "second_popup":
            next_tab = Mock(url="about:blank", is_closed=Mock(return_value=False),
                            wait_for_load_state=AsyncMock(), title=AsyncMock(return_value="Later"))
            s._pages.append(next_tab)
            s._follow_popup(popup, next_tab)
            await asyncio.gather(*s._popup_reports)
        if change == "cancel":
            raise asyncio.CancelledError
        return "Receipt tree"

    s._aria = read
    if change == "popup":
        result = await s.click("#open")
        assert (result["title"], result["dom"]) == ("Receipt", "Receipt tree")
        assert [row["type"] for row in result["effects"]["events"]] == ["popup"]
        assert result["effects"]["tabs"]["opened"][0]["url"] == popup.url
    elif change == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await s.click("#open")
    elif change == "standalone":
        with pytest.raises(RuntimeError, match="page_state target changed"):
            await s.page_state()
    else:
        with pytest.raises(RuntimeError, match="page_state target changed"):
            await s.click("#open")
    assert observed == ([opener, popup] if change in ("popup", "second_popup", "cancel") else [opener])
    assert opener not in s._seen and not s._popup_reports
    if change == "standalone":
        s._click.assert_not_awaited()
    else:
        s._click.assert_awaited_once_with(opener, "#open")


@pytest.mark.asyncio
@pytest.mark.parametrize("click", [True, False])
async def test_popup_is_not_assumed_to_be_the_last_tab(tmp_path, click):
    s, opener, popup = _tabs(tmp_path)
    if not click:
        asyncio.get_running_loop().call_soon(opener.click.side_effect)
    actual = await s.expect_popup("#open", click_action=click)
    assert actual == {"url": popup.url, "title": "Receipt", "page_index": 1}
    assert opener.click.await_count == int(click)
    assert not s._popup_waiters


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["closed", "reconnected", "navigated"])
async def test_lost_popup_never_describes_another_tab(tmp_path, change):
    s, opener, popup = _tabs(tmp_path)

    async def lost():
        if change == "closed":
            popup.is_closed.return_value = True
        elif change == "navigated":
            popup.url = "about:blank#updated"
        else:
            s.events = EventLog()
        return "Old"

    popup.title.side_effect = lost
    with pytest.raises(NotReady, match="popup"):
        await s.expect_popup("#open")
    opener.click.assert_awaited_once()


@pytest.mark.asyncio
async def test_popup_click_obeys_existing_host_policy(tmp_path):
    s, opener, _ = _tabs(tmp_path)
    s._allow = ["allowed.test"]
    with pytest.raises(RuntimeError, match="allowlist"):
        await s.expect_popup("#open")
    opener.click.assert_not_awaited()
    assert not s._popup_waiters


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["close", "disconnect", "timeout", "cancel", "unrelated"])
async def test_no_popup_waiter_survives_its_opener_or_deadline(tmp_path, outcome):
    s, opener, popup = _tabs(tmp_path)
    if outcome == "timeout":
        s.nav_timeout = 20
    wait = asyncio.create_task(s.expect_popup("unused", click_action=False))
    await asyncio.sleep(0)
    assert opener in s._popup_waiters
    if outcome == "close":
        s._on_page_closed(opener)
    elif outcome == "disconnect":
        s._end_stream("disconnected")
    elif outcome == "unrelated":
        s._notify_popup(Mock(), popup)
        assert opener in s._popup_waiters and not wait.done()
        s._end_stream("closed")
    elif outcome == "cancel":
        wait.cancel()
    error = {"timeout": TimeoutError, "cancel": asyncio.CancelledError}.get(outcome, NotReady)
    with pytest.raises(error) as exc:
        await asyncio.wait_for(wait, 2)
    if outcome == "timeout":
        assert "popup wait timed out" in str(exc.value)
    assert not s._popup_waiters
    opener.click.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelling_one_reader_does_not_steal_the_popup(tmp_path):
    s, opener, popup = _tabs(tmp_path)
    one, two = [asyncio.create_task(s.expect_popup("unused", click_action=False)) for _ in range(2)]
    await asyncio.sleep(0)
    one.cancel()
    with pytest.raises(asyncio.CancelledError):
        await one
    opener.click.side_effect()
    assert (await asyncio.wait_for(two, 2))["url"] == popup.url
    assert not s._popup_waiters


@pytest.mark.asyncio
async def test_title_lookup_shares_the_original_deadline(tmp_path):
    s, opener, popup = _tabs(tmp_path)
    s.nav_timeout = 50
    exited = asyncio.Event()

    async def no_reply():
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    popup.title.side_effect = no_reply
    with pytest.raises(TimeoutError, match="popup wait timed out"):
        await asyncio.wait_for(s.expect_popup("#open"), 2)
    opener.click.assert_awaited_once()
    assert exited.is_set() and not s._popup_waiters


@pytest.mark.asyncio
async def test_opener_crash_ends_a_passive_wait(tmp_path):
    s, opener, _ = _tabs(tmp_path)
    s.target_id = AsyncMock(return_value="opener")
    s._setup_page(opener)
    await s._target_jobs[opener]
    crash = next(fn for (name, fn), _ in opener.on.call_args_list if name == "crash")
    wait = asyncio.create_task(s.expect_popup("unused", click_action=False))
    await asyncio.sleep(0)
    crash(opener)
    with pytest.raises(NotReady, match="popup"):
        await asyncio.wait_for(wait, 2)
    assert not s._popup_waiters and len(s.events.since(0, {"crash"})) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_popup_in_chrome(tmp_path, driver, local_document):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("worker", headless=True, private=True, driver=driver)
        page = s._require_page()
        await page.set_content(f'<a id="open" target="_blank" href="{local_document}">Receipt</a>')
        cursor = s.events.last
        result = await s.expect_popup("#open")
        assert result == {"url": local_document, "title": "Local document", "page_index": 1}
        assert (await s.pages())[1]["url"] == local_document
        events = await s.observations(after=cursor, types=["popup"], timeout=5)
        assert len(events.items) == 1 and events.items[0].tab == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_cancelled_popup_waits_release_listeners_and_tasks(tmp_path, driver):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("observer", headless=True, private=True, driver=driver)
        page = s._require_page()

        def listeners():
            return {kind: len(page._impl_obj.listeners(kind)) for kind in ("popup", "close", "crash")}

        before, tasks = listeners(), asyncio.all_tasks()
        for _ in range(25):
            wait = asyncio.create_task(s.expect_popup("unused", click_action=False))
            await asyncio.sleep(0)
            assert not wait.done()
            wait.cancel()
            with pytest.raises(asyncio.CancelledError):
                await wait
        await asyncio.sleep(0)
        assert listeners() == before
        assert not asyncio.all_tasks() - tasks
        assert not s._popup_waiters
