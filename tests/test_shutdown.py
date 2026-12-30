import asyncio
from unittest.mock import AsyncMock

import pytest

from hutch import Session


@pytest.mark.asyncio
async def test_concurrent_close_and_cancellation_share_one_shutdown(tmp_path):
    session = Session("local", str(tmp_path / "p"), headless=True)
    started, release = asyncio.Event(), asyncio.Event()
    context = session._context = AsyncMock()
    session._owned = True

    async def close():
        started.set()
        await release.wait()

    context.close.side_effect = close
    owner = asyncio.create_task(session.close())
    await asyncio.wait_for(started.wait(), 3)
    others = [asyncio.create_task(session.close()) for _ in range(20)]
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(owner, 2)
    release.set()
    await asyncio.wait_for(asyncio.gather(*others), 3)
    assert not session.is_alive and not session._closing
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_unresponsive_target_does_not_prevent_owned_context_close(tmp_path):
    session = Session("local", str(tmp_path / "p"), headless=True)
    context = session._context = AsyncMock()
    session._owned = True
    channel = session._cdp_session = AsyncMock()
    channel.detach.side_effect = asyncio.Event().wait
    await asyncio.wait_for(session.close(), 3)
    assert not session.is_alive
    context.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_close_waits_for_owned_child_reaping(tmp_path, monkeypatch):
    from concurrent.futures import Future

    session = Session("local", str(tmp_path / "p"), headless=True, private=True)
    session._context = AsyncMock()
    session._owned = True
    session._relay = AsyncMock()
    browser = session._browser = AsyncMock()
    sent = asyncio.Event()
    channel = AsyncMock()
    channel.send.side_effect = lambda method: sent.set()
    session._browser.new_browser_cdp_session.return_value = channel
    # A PID probe can already report a zombie as gone while wait() is pending.
    poll = AsyncMock(return_value=True)
    monkeypatch.setattr("hutch.session._browser.wait_closed", poll)
    exited = session._child_exit = Future()
    closing = asyncio.create_task(session.close())
    await asyncio.wait_for(sent.wait(), 2)
    try:
        assert not closing.done() and not browser.close.called
    finally:
        exited.set_result(True)
        await asyncio.wait_for(closing, 2)
    poll.assert_not_called()
    channel.send.assert_awaited_once_with("Browser.close")
    assert session._child_exit is None


@pytest.mark.parametrize("failed", [False, True])
def test_private_reaper_reports_only_confirmed_exits(failed):
    from concurrent.futures import Future
    from unittest.mock import Mock

    from hutch import browser

    process = Mock()
    if failed:
        process.wait.side_effect = OSError("cannot wait")
    signal = Future()
    browser._reap_private(process, signal)
    process.wait.assert_called_once_with()
    assert signal.result(timeout=1) is (not failed)
