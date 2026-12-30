"""Snapshot reads must leave the newest valid observation intact."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady
from hutch.events import EventLog


def _reader(tmp_path):
    s = Session("local", str(tmp_path), capture=False)
    p = Mock(url="about:blank", is_closed=Mock(return_value=False),
             title=AsyncMock(return_value="Draft"), aria_snapshot=AsyncMock(return_value="whole"))
    s._pages = [p]
    s._active_page = s._require_page = Mock(return_value=p)
    return s, p


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["whole", "selector", "interactive"])
@pytest.mark.parametrize("change", ["switch", "navigate", "frame", "disconnect"])
async def test_snapshot_does_not_publish_after_target_or_document_change(tmp_path, stage, change):
    s, tab = _reader(tmp_path)
    s._remember_snapshot(tab, tab.url, "last known", 0)

    async def change_while_reading(*args, **kwargs):
        if change == "switch":
            s._active_page.return_value = Mock(url=tab.url)
        elif change == "navigate":
            tab.url += "#changed"
        elif change == "frame":
            s._dom_generation[tab] = object()
        else:
            s._end_stream("disconnected")
            s.events = EventLog()
        return '- button "Obsolete" [ref=e1]'

    s._aria = AsyncMock(return_value='- button [ref=e1]')
    if stage == "interactive":
        s._name_unnamed = change_while_reading
    elif stage == "selector":
        tab.aria_snapshot = change_while_reading
    else:
        s._aria = change_while_reading
    with pytest.raises(NotReady, match="aria_snapshot"):
        await s.aria_snapshot(selector="main" if stage == "selector" else None, interactive=stage == "interactive")
    assert s._seen[tab][1] == "last known"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_tick", [False, True])
async def test_older_snapshot_cannot_invalidate_a_newer_cursor(tmp_path, monkeypatch, same_tick):
    s, tab = _reader(tmp_path)
    if same_tick:
        monkeypatch.setattr("hutch.session.time", SimpleNamespace(time=time.time, monotonic=lambda: 10.0))
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked(page):
        started.set()
        await release.wait()
        return "older"

    s._aria = blocked
    pending = asyncio.create_task(s.aria_snapshot(diff=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        s._aria = AsyncMock(return_value="newer")
        current = await s.page_state(dom_cursor="")
    finally:
        release.set()
    with pytest.raises(NotReady, match="superseded"):
        await pending
    assert s._seen[tab][1] == "newer"
    assert (await s.page_state(dom_cursor=current["dom_cursor"]))["dom_reused"]


@pytest.mark.asyncio
async def test_cancel_during_name_lookup_does_not_advance_seen(tmp_path):
    s, tab = _reader(tmp_path)
    s._aria = AsyncMock(return_value="first")
    first = await s.page_state(dom_cursor="")
    started = asyncio.Event()

    async def blocked(*args):
        started.set()
        await asyncio.Future()

    s._aria = AsyncMock(return_value='- button [ref=e1]')
    s._name_unnamed = blocked
    pending = asyncio.create_task(s.aria_snapshot(interactive=True))
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert s._seen[tab][1] == "first"
    assert s._dom_cursors[tab][1] == first["dom_cursor"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["playwright", "patchright"])
async def test_real_navigation_during_snapshot_requires_a_new_read(tmp_path, backend, monkeypatch):
    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("local", headless=True, driver=backend, private=True)
        tab = s._require_page()
        await tab.set_content("<button>Old</button>")
        original = s._aria

        async def read(page):
            raw = await original(page)
            await page.goto("data:text/html,<button>Current</button>")
            return raw

        with monkeypatch.context() as patch:
            patch.setattr(s, "_aria", read)
            with pytest.raises(NotReady, match="aria_snapshot"):
                await s.aria_snapshot()
        assert tab not in s._seen
        fresh = await s.aria_snapshot(diff=True)
        assert "Current" in fresh and "Old" not in fresh


@pytest.mark.asyncio
async def test_full_and_interactive_reads_skip_unrequested_diffs(tmp_path, monkeypatch):
    from hutch import snapshot

    s, _ = _reader(tmp_path)
    compute = Mock(wraps=snapshot.diff)
    monkeypatch.setattr(snapshot, "diff", compute)
    first, second = '- button "One" [ref=e1]', '- button "Two" [ref=e1]'
    s._aria = AsyncMock(side_effect=[first, second, second, second])
    assert await s.aria_snapshot() == first
    assert await s.aria_snapshot() == second
    assert "Two" in await s.aria_snapshot(interactive=True)
    compute.assert_not_called()
    assert await s.aria_snapshot(diff=True) == "no changes"
    compute.assert_called_once_with(second, second)
