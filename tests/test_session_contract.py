import pytest

from hutch import Pool, commands


@pytest.mark.asyncio
@pytest.mark.windowless
async def test_read_history_preserves_focus_and_rejects_stale_identity(tmp_path):
    first, second = tmp_path / "first.html", tmp_path / "second.html"
    first.write_text("<title>First</title>")
    second.write_text("<title>Second</title>")
    async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
        session = await pool.create("local", headless=True, driver="playwright", private=True)
        await session.goto(first.as_uri())
        await session.goto(second.as_uri())
        by_index = await session.history(tab_index=0)
        target = by_index["target_id"]
        assert by_index["entries"][by_index["current_index"]]["url"] == second.as_uri()
        assert first.as_uri() in [entry["url"] for entry in by_index["entries"]]
        await session.new_page()
        active = await session.target_id()
        assert active != target
        assert (await commands.call(session, "history", {"target_id": target}))["target_id"] == target
        assert await session.target_id() == active
        for kwargs in ({"tab_index": -1}, {"tab_index": True}, {"target_id": 0},
                       {"target_id": ""}, {"tab_index": 0, "target_id": target}):
            with pytest.raises(ValueError):
                await session.history(**kwargs)
        await session.close_page(0)
        with pytest.raises(ValueError, match="target"):
            await session.history(target_id=target)
        assert await session.target_id() == active


@pytest.mark.asyncio
async def test_history_obeys_holds_and_releases_cdp_on_timeout(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from hutch import Session
    from hutch.errors import NotReady

    session = Session("test", str(tmp_path / "test"), headless=True)
    page = Mock()
    page.is_closed.return_value = False
    session._pages = [page]
    session._target_ids[page] = "id"
    session._context = Mock()
    channel = AsyncMock()
    session._context.new_cdp_session = AsyncMock(return_value=channel)
    monkeypatch.setattr(session, "_require_active", lambda: None)
    monkeypatch.setattr(session, "_held_elsewhere", lambda _: True)
    with pytest.raises(NotReady, match="held"):
        await session.history(tab_index=0)
    session._context.new_cdp_session.assert_not_called()
    monkeypatch.setattr(session, "_held_elsewhere", lambda _: False)

    async def hang(_):
        await asyncio.Event().wait()

    channel.send.side_effect = hang
    with pytest.raises(TimeoutError, match="history"):
        await session.history(target_id="id", timeout=.02)
    channel.detach.assert_awaited_once()
