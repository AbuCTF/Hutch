"""Recovery work belongs to the connection that failed."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session, driver
from hutch.events import EventLog
from hutch.session import SessionState


def connected(tmp_path):
    s = Session("local", str(tmp_path), headless=True)
    s.state = SessionState.ACTIVE
    s._context = AsyncMock()
    s._context.new_page.return_value = Mock(goto=AsyncMock(), close=AsyncMock(), is_closed=Mock(return_value=False))
    s._focus = Mock(url="data:text/html,<title>fixture</title>")
    return s


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_late_page_creation_cannot_change_reconnected_session(tmp_path, failed):
    s = connected(tmp_path)
    new_context, new_stream = AsyncMock(), EventLog()
    old_page, new_channel = AsyncMock(), AsyncMock()

    async def reconnect():
        s.events.finish("disconnected")
        s._context, s.events, s._cdp_session = new_context, new_stream, new_channel
        if failed:
            raise driver.TARGET_CLOSED[0]("old browser closed")
        return old_page

    s._context.new_page.side_effect = reconnect
    assert not await s._recover_page()
    assert s.events is new_stream and new_stream.terminal is None
    assert s._context is new_context and s._cdp_session is new_channel
    assert s.state == SessionState.ACTIVE
    old_page.goto.assert_not_awaited()
    new_context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_late_read_error_does_not_retry_against_new_browser(tmp_path):
    s = connected(tmp_path)
    page = AsyncMock()
    s._active_page = Mock(return_value=page)
    s._remember_masked = AsyncMock()
    s._recover_page = AsyncMock(return_value=True)

    async def reconnect():
        s.events.finish("disconnected")
        s.events = EventLog()
        s._context = AsyncMock()
        raise driver.TARGET_CLOSED[0]("old browser closed")

    page.content.side_effect = reconnect
    with pytest.raises(driver.TARGET_CLOSED):
        await s.content()
    page.content.assert_awaited_once()
    s._recover_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_opening_a_recovery_tab_needs_no_cookie_enumeration(tmp_path, caplog):
    s = connected(tmp_path)
    with caplog.at_level("INFO", logger="hutch.session"):
        assert await s._recover_page()
    s._context.cookies.assert_not_awaited()
    s._context.new_page.assert_awaited_once()
    assert "data:text/html" not in caplog.text


@pytest.mark.asyncio
async def test_late_navigation_cannot_drop_new_connection_channel(tmp_path):
    s = connected(tmp_path)
    replacement = AsyncMock()

    async def reconnect(*args, **kwargs):
        s.events.finish("disconnected")
        s.events = EventLog()
        s._context = AsyncMock()
        s._cdp_session = replacement

    s._context.new_page.return_value.goto.side_effect = reconnect
    assert not await s._recover_page()
    assert s._cdp_session is replacement


@pytest.mark.asyncio
async def test_watchdog_probes_browser_without_reading_context_data(tmp_path, monkeypatch):
    s = connected(tmp_path)
    s._browser_cdp = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()]))
    await s._watchdog_loop()
    s._context.cookies.assert_not_awaited()
    s._browser_cdp.send.assert_awaited_once_with("Browser.getVersion")


@pytest.mark.asyncio
async def test_failed_restore_does_not_retry_reads_on_blank_replacement(tmp_path):
    s = connected(tmp_path)
    s._context.new_page.return_value.goto.side_effect = RuntimeError("navigation failed")
    assert not await s._recover_page()
    assert s.events.terminal is None
    s._context.new_page.return_value.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_watchdog_failure_from_an_old_stream_cannot_open_a_tab(tmp_path, monkeypatch):
    s = connected(tmp_path)
    s._browser_cdp = AsyncMock()

    async def reconnect(method):
        s.events.finish("disconnected")
        s.events = EventLog()
        s._context = AsyncMock()
        raise driver.TARGET_CLOSED[0]("old browser closed")

    s._browser_cdp.send.side_effect = reconnect
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()]))
    await s._watchdog_loop()
    s._context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_recovery_closes_only_its_new_page(tmp_path):
    s = connected(tmp_path)
    page = s._context.new_page.return_value
    original = s._focus = Mock(close=AsyncMock(), url="data:text/html,original")
    entered = asyncio.Event()

    async def wait(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    page.goto.side_effect = wait
    job = asyncio.create_task(s._recover_page())
    await asyncio.wait_for(entered.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    page.close.assert_awaited_once()
    original.close.assert_not_awaited()
    assert s._focus is original


@pytest.mark.asyncio
async def test_retry_reads_from_replacement_after_renderer_crash(tmp_path):
    s = connected(tmp_path)
    first, replacement = s._focus, s._context.new_page.return_value
    first.content = AsyncMock(side_effect=driver.ERRORS[0]("Page.content: Target crashed "))
    replacement.content = AsyncMock(return_value="fresh")
    s._focus = first
    s._active_page = lambda: s._focus
    s._remember_masked = AsyncMock()
    assert await s.content() == "fresh"
    first.content.assert_awaited_once()
    replacement.content.assert_awaited_once()
    assert s._focus is replacement


@pytest.mark.asyncio
async def test_recovery_does_not_take_focus_back_after_user_switch(tmp_path):
    s = connected(tmp_path)
    other = Mock()
    page = s._context.new_page.return_value

    async def switched(*args, **kwargs):
        s._focus = other

    page.goto.side_effect = switched
    assert not await s._recover_page()
    assert s._focus is other
    page.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_recovery_uses_only_the_affected_tab_address(tmp_path):
    s = connected(tmp_path)
    current = "data:text/html,<title>selected</title>"
    s._focus = Mock(url=current)
    assert await s._recover_page()
    s._context.new_page.return_value.goto.assert_awaited_once_with(current, wait_until="load", timeout=15000)


@pytest.mark.asyncio
async def test_read_losing_focus_before_the_error_cannot_restore_another_tab(tmp_path):
    s = connected(tmp_path)
    page = s._focus = Mock()
    s._active_page = lambda: s._focus
    s._remember_masked = AsyncMock()
    s._recover_page = AsyncMock(return_value=False)

    async def switch():
        s._focus = Mock()
        raise driver.TARGET_CLOSED[0]("old browser closed")

    page.content = AsyncMock(side_effect=switch)
    with pytest.raises(driver.TARGET_CLOSED):
        await s.content()
    s._recover_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["chrome://settings/", "javascript:void(0)", "about:srcdoc"])
async def test_internal_and_script_addresses_are_not_restored(tmp_path, url):
    s = connected(tmp_path)
    s._focus.url = url
    assert not await s._recover_page()
    s._context.new_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_unclaimed_human_tab_is_never_restored(tmp_path):
    s = connected(tmp_path)
    s.headless = False
    assert not await s._recover_page()
    s._context.new_page.assert_not_awaited()


def test_script_exception_is_not_a_renderer_crash():
    from hutch.session import _is_disconnect

    assert not _is_disconnect(driver.ERRORS[0]("Page.evaluate: Error: Target crashed"))


@pytest.mark.asyncio
async def test_recovery_cannot_close_a_replacement_claimed_elsewhere(tmp_path):
    s = connected(tmp_path)
    page = s._context.new_page.return_value
    s._lease = Mock(return_value=False)
    assert not await s._recover_page()
    page.goto.assert_not_awaited()
    page.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_announces_its_tab_until_lease_acquisition(tmp_path):
    from pathlib import Path

    s = connected(tmp_path)
    marker = Path(s._opening_dir()) / s._owner
    s._lease = Mock(side_effect=lambda _: marker.exists())
    assert await s._recover_page()
    s._lease.assert_called_once()
    assert not marker.exists()
