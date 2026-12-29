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
