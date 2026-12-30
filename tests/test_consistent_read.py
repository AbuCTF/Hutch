"""A page read must not outlive its target or overwrite newer observations."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session


def setup_page(tmp_path):
    s = Session("reader", str(tmp_path), capture=False)
    page = Mock(url="about:blank", title=AsyncMock(return_value="First"),
                is_closed=Mock(return_value=False))
    s._pages = [page]
    s._active_page = lambda: page
    s._watch(page)
    callbacks = {name: fn for (name, fn), _ in page.on.call_args_list}
    return s, page, callbacks


@pytest.mark.asyncio
async def test_plain_page_state_never_combines_documents(tmp_path):
    s, page, callbacks = setup_page(tmp_path)
    calls = []

    async def read(tab):
        calls.append(tab)
        if len(calls) == 1:
            page.url = "data:text/html,<title>Second</title>"
            callbacks["framenavigated"](page.main_frame)
            return "obsolete tree"
        return "second tree"

    s._aria = read
    page.title.side_effect = ["First", "Second"]
    state = await s.page_state()
    assert state == {"title": "Second", "url": page.url, "dom": "second tree", "changes": None}
    assert calls == [page, page]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["navigate", "switch"])
async def test_stop_on_repeated_navigation_or_target_switch(tmp_path, change):
    s, page, callbacks = setup_page(tmp_path)
    calls = []

    async def read(tab):
        calls.append(tab)
        if change == "navigate":
            callbacks["framenavigated"](page.main_frame)
        else:
            s._active_page = Mock(return_value=Mock(url=page.url))
        return "obsolete tree"

    s._aria = read
    with pytest.raises(RuntimeError, match="page_state"):
        await s.page_state()
    assert len(calls) == (2 if change == "navigate" else 1)
    assert page not in s._seen


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["frameattached", "framedetached"])
async def test_frame_membership_changes_invalidate_inflight_tree(tmp_path, event):
    s, page, callbacks = setup_page(tmp_path)
    s._aria = AsyncMock(return_value="current")
    first = await s.page_state(dom_cursor="")

    async def read(tab):
        callbacks[event](Mock())
        return "old child"

    s._aria = read
    with pytest.raises(RuntimeError, match="page_state"):
        await s.page_state(dom_cursor=first["dom_cursor"], dom_patch=True)
    assert page not in s._dom_cursors and s._seen[page][1] == "current"


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, ""])
@pytest.mark.parametrize("same_tick", [False, True])
async def test_older_read_cannot_replace_a_newer_cursor(tmp_path, cursor, same_tick, monkeypatch):
    s, page, _ = setup_page(tmp_path)
    if same_tick:
        monkeypatch.setattr("hutch.session.time", SimpleNamespace(time=time.time, monotonic=lambda: 10.0))
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(tab):
        entered.set()
        await release.wait()
        return "old"

    s._aria = delayed
    first = asyncio.create_task(s.page_state(dom_cursor=cursor))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        s._aria = AsyncMock(return_value="new")
        latest = await s.page_state(dom_cursor="")
    finally:
        release.set()
    with pytest.raises(RuntimeError, match="newer"):
        await first
    assert s._seen[page][1] == "new"
    assert (await s.page_state(dom_cursor=latest["dom_cursor"]))["dom_reused"]


@pytest.mark.asyncio
async def test_title_error_drains_sibling_tree_read(tmp_path):
    s, page, _ = setup_page(tmp_path)
    entered = asyncio.Event()
    jobs = []

    async def read(tab):
        jobs.append(asyncio.current_task())
        entered.set()
        await asyncio.Event().wait()

    async def title():
        await entered.wait()
        raise ValueError("no title")

    page.title = title
    s._aria = read
    try:
        with pytest.raises(ValueError, match="no title"):
            await asyncio.wait_for(s.page_state(), 2)
        assert len(jobs) == 1 and jobs[0].cancelled()
    finally:
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.asyncio
async def test_repeated_cancel_waits_for_snapshot_cleanup(tmp_path):
    s, _, _ = setup_page(tmp_path)
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read(tab):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()

    s._aria = read
    owner = asyncio.create_task(s.page_state())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        owner.cancel()
        await asyncio.wait_for(cleanup.wait(), 2)
        owner.cancel()
        await asyncio.sleep(0)
        assert not owner.done()
    finally:
        release.set()
        await asyncio.gather(owner, return_exceptions=True)
    assert owner.cancelled()
    assert not s._seen


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_new_document_and_detached_frame_during_chrome_read(tmp_path, driver, monkeypatch):
    from hutch import Pool

    async with Pool(tmp_path) as pool:
        session = await pool.create("reader", headless=True, private=True, driver=driver)
        await session.goto("data:text/html,<title>First</title><button>Obsolete</button>")
        snapshot = session._aria
        actions = ["navigate"]

        async def read(page):
            tree = await snapshot(page)
            if actions:
                action = actions.pop()
                if action == "navigate":
                    await page.goto("data:text/html,<title>Second</title><button>Current</button><iframe></iframe>")
                else:
                    async with page.expect_event("framedetached", timeout=10000):
                        await page.evaluate("document.querySelector('iframe').remove()")
            return tree

        monkeypatch.setattr(session, "_aria", read)
        state = await session.page_state()
        assert state["title"] == "Second" and "Current" in state["dom"]
        assert "Obsolete" not in state["dom"]
        first = await session.page_state(dom_cursor="")
        actions.append("detach")
        with pytest.raises(RuntimeError, match="frame"):
            await session.page_state(dom_cursor=first["dom_cursor"])
        fresh = await session.page_state(dom_cursor=first["dom_cursor"])
        assert not fresh["dom_reused"] and "Current" in fresh["dom"]
