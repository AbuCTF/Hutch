"""Session.snapshot must describe one document and commit its cursor on success."""

from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady
from hutch.events import EventLog


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disconnect", "reconnect", "first_tab"])
async def test_context_only_snapshot_does_not_cross_session_boundaries(tmp_path, change):
    s = Session("reader", str(tmp_path), capture=True)
    s._active_page = Mock(return_value=None)
    s._context = Mock(cookies=AsyncMock(return_value=[]))
    first = await s.snapshot()
    assert first.dom is None and first.url == ""
    s.context._next_seq()

    async def interrupt():
        if change == "disconnect":
            s.events.terminal = "closed"
        elif change == "reconnect":
            s.events = EventLog()
        else:
            s._active_page.return_value = Mock()
        return []

    s._context.cookies.side_effect = interrupt
    with pytest.raises(NotReady, match="changed"):
        await s.snapshot()
    assert s._snapshot_cursor == first.cursor


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["title", "tree", "image", "storage", "final"])
async def test_snapshot_stops_before_next_read_and_preserves_cursor(tmp_path, stage):
    s = Session("reader", str(tmp_path), capture=True)
    tab = Mock(url="about:blank")
    s._active_page = Mock(return_value=tab)
    s._context = Mock()
    s.context._next_seq()
    calls = []

    def read(name, value):
        async def part(*args, **kwargs):
            calls.append(name)
            if name == stage:
                if stage == "tree":
                    s._active_page.return_value = Mock(url=tab.url)
                elif stage == "image":
                    tab.url += "#new"
                else:
                    s._dom_generation[tab] = object()
            return value

        return part

    tab.title = read("title", "First")
    s._aria = read("tree", "First tree")
    s._shoot = read("image", b"fixture")
    tab.evaluate = read("storage", {})
    s._context.cookies = read("final", [])
    old = s.context._last_cookies
    with pytest.raises(NotReady, match="changed"):
        await s.snapshot(screenshot=True, storage=True)
    assert calls == ["title", "tree", "image", "storage", "final"][:len(calls)]
    assert calls[-1] == stage
    assert s._snapshot_cursor == 0 and s.context._last_cookies is old


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_snapshot_rejects_navigation_and_recovers_on_next_read(tmp_path, driver, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("mixed", headless=True, private=True, driver=driver)
        page = s._require_page()
        await page.goto("data:text/html,<title>First</title><button>First</button>")
        read = s._aria
        cursor = s._snapshot_cursor

        async def navigate(tab):
            tree = await read(tab)
            await tab.goto("data:text/html,<title>Second</title><button>Second</button>")
            return tree

        with monkeypatch.context() as patch:
            patch.setattr(s, "_aria", navigate)
            shot = AsyncMock(return_value=b"wrong page")
            patch.setattr(page, "screenshot", shot)
            with pytest.raises(NotReady, match="changed"):
                await s.snapshot(screenshot=True)
            shot.assert_not_awaited()
        assert s._snapshot_cursor == cursor
        fresh = await s.snapshot(screenshot=True)
        assert fresh.title == "Second" and "Second" in fresh.dom and "First" not in fresh.dom
        assert fresh.screenshot.startswith(b"\x89PNG")
        assert fresh.cursor == s._snapshot_cursor > cursor
