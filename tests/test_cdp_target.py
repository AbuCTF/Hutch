"""A page CDP channel must follow the selected tab."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session


@pytest.mark.asyncio
async def test_commands_follow_tab_switch_and_close(tmp_path):
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        s = await pool.create("local", headless=True, private=True, driver="playwright")
        await s.goto("data:text/html,<title>First</title>")

        async def selected():
            info = await s.cdp_send("Target.getTargetInfo")
            assert info["targetInfo"]["targetId"] == await s.target_id()

        await selected()
        first = s._require_page()
        await s.new_page()
        await selected()
        await s.switch_page(0)
        await selected()
        await first.close()
        await selected()
        await s.cdp_close()
        await s.cdp_close()
        await selected()


def fixture(tmp_path):
    s = Session("local", str(tmp_path))
    s._context = Mock()
    s._require_page = Mock(return_value=Mock())
    channel = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def attach(page):
        entered.set()
        await release.wait()
        return channel

    s._context.new_cdp_session = AsyncMock(side_effect=attach)
    return s, channel, entered, release


@pytest.mark.asyncio
async def test_concurrent_first_commands_share_one_channel(tmp_path):
    s, channel, entered, release = fixture(tmp_path)
    tasks = [asyncio.create_task(s.cdp_send("Page.enable")) for _ in range(12)]
    await asyncio.wait_for(entered.wait(), 2)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    release.set()
    await asyncio.wait_for(asyncio.gather(*tasks[1:]), 2)
    assert s._context.new_cdp_session.await_count == 2  # cancelled attempt plus one successful attach
    assert channel.send.await_count == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["page", "context"])
async def test_target_change_during_attach_prevents_dispatch(tmp_path, change):
    s, channel, entered, release = fixture(tmp_path)
    task = asyncio.create_task(s.cdp_send("Page.enable"))
    await asyncio.wait_for(entered.wait(), 2)
    if change == "page":
        s._require_page.return_value = Mock()
    else:
        s._context = Mock()
    release.set()
    with pytest.raises(RuntimeError, match="target changed"):
        await asyncio.wait_for(task, 2)
    channel.send.assert_not_awaited()
    channel.detach.assert_awaited_once()
    assert s._cdp_session is None


@pytest.mark.asyncio
async def test_pending_command_does_not_block_channel_close(tmp_path):
    s, channel, _, release = fixture(tmp_path)
    release.set()
    sent = asyncio.Event()

    async def pending(*args):
        sent.set()
        await asyncio.Event().wait()

    channel.send.side_effect = pending
    task = asyncio.create_task(s.cdp_send("Page.crash"))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        await asyncio.wait_for(s.cdp_close(), 2)
        channel.detach.assert_awaited_once()
        assert s._cdp_session is None
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_cancellation_as_old_channel_detaches_never_dispatches_on_new_tab(tmp_path):
    s, channel, _, release = fixture(tmp_path)
    release.set()
    await s.cdp_send("Page.enable")
    s._require_page.return_value = Mock()
    replacement = AsyncMock()
    s._context.new_cdp_session = AsyncMock(return_value=replacement)

    async def detach():
        command.cancel()

    channel.detach.side_effect = detach
    command = asyncio.create_task(s.cdp_send("Page.enable"))
    with pytest.raises(asyncio.CancelledError):
        await command
    replacement.send.assert_not_awaited()
    s._context.new_cdp_session.assert_not_awaited()
