"""Target ownership follows one browser connection, even without page-close events."""

import asyncio
import gc
import json
import os
import weakref
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session
from hutch.errors import NotReady
from hutch.events import EventLog


def _tab():
    return Mock(url="about:blank", is_closed=Mock(return_value=False))


def _connected(tmp_path):
    s = Session("local", str(tmp_path), headless=True)
    s._browser, s._context = Mock(), Mock()
    tab = _tab()
    s._focus = s._front = tab
    s._pages = [tab]
    s._target_ids[tab] = "T1"
    assert s._lease(tab)
    s._remember_snapshot(tab, tab.url, "first", 1)
    return s, tab


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["disconnect", "broken_context"])
async def test_connection_loss_forgets_live_tab_state_but_only_releases_own_leases(tmp_path, loss):
    s, tab = _connected(tmp_path)
    old = weakref.ref(tab)
    mine = Path(s._lease_file("T1"))
    other = Path(s._lease_file("T2"))
    other.write_text(json.dumps({"owner": "peer", "pid": os.getpid(), "session": "peer"}))
    s._leased["T2"] = _tab()  # a foreign lease explicitly selected by target id
    child = _tab()
    s._openers[child] = tab
    s._read_at[tab] = 123
    s._dom_cursors[tab] = (s.events.stream_id, "earlier")
    assert mine.exists()
    if loss == "disconnect":
        s._on_browser_gone()
    else:
        s._context.new_page = AsyncMock(side_effect=RuntimeError("gone"))
        assert not await s._recover_page()
    assert s.events.terminal and not s.is_alive
    assert not mine.exists() and other.exists() and not s._leased
    assert not s._pages and s._front is None and s._focus is None
    assert child not in s._openers
    assert not s._seen and not s._read_at and not s._dom_cursors and not s._target_ids
    del tab
    gc.collect()
    assert old() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["creation", "identity"])
@pytest.mark.parametrize("change", ["replace", "disconnect", "tab_closed"])
async def test_new_page_never_adopts_a_result_from_an_old_connection(tmp_path, during, change):
    s, first = _connected(tmp_path)
    opened, replacement = _tab(), _tab()
    started, release = asyncio.Event(), asyncio.Event()

    async def wait():
        started.set()
        await release.wait()

    async def create():
        s._pages.append(opened)
        s._target_ids[opened] = "opened"
        if during == "creation":
            await wait()
        else:
            s._target_jobs[opened] = asyncio.create_task(wait())
        return opened

    s._context.new_page = create
    pending = asyncio.create_task(s.new_page())
    try:
        await asyncio.wait_for(started.wait(), 2)
        if change == "tab_closed":
            opened.is_closed.return_value = True
            s._pages.remove(opened)
        else:
            s._on_browser_gone()
            if change == "replace":
                s._context = Mock()
                s._browser = Mock()
                s.events = EventLog()
                s._focus, s._pages = replacement, [replacement]
    finally:
        release.set()
    with pytest.raises(NotReady, match="opening"):
        await pending
    if change == "replace":
        assert s._focus is replacement and s._pages == [replacement]
    if change == "tab_closed":
        assert s._focus is first
    assert s._focus is not opened and "opened" not in s._leased
    assert not Path(s._opened_dir(), "opened").exists()
    assert not list(Path(s._opening_dir()).iterdir())


@pytest.mark.asyncio
async def test_cancel_during_target_lookup_does_not_cancel_other_readers(tmp_path):
    s, first = _connected(tmp_path)
    opened = _tab()
    started, release = asyncio.Event(), asyncio.Event()

    async def identify():
        started.set()
        await release.wait()
        s._target_ids[opened] = "opened"

    async def create():
        s._pages.append(opened)
        s._target_jobs[opened] = asyncio.create_task(identify())
        return opened

    s._context.new_page = create
    pending = asyncio.create_task(s.new_page())
    try:
        await asyncio.wait_for(started.wait(), 2)
        job = s._target_jobs[opened]
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        release.set()
    assert s._focus is first
    await asyncio.wait_for(job, 2)
    assert s._target_ids[opened] == "opened" and "opened" not in s._leased
    assert not list(Path(s._opening_dir()).iterdir())


def test_simultaneous_openings_keep_the_other_agents_marker_visible(tmp_path):
    one = Session("local", str(tmp_path), headless=True)
    two = Session("peer", str(tmp_path), headless=True)
    assert not two._another_opens()
    with one._opening():
        assert two._another_opens() and not one._another_opens()
        with one._opening():
            assert two._another_opens()
        assert two._another_opens()
    assert not two._another_opens()


@pytest.mark.asyncio
async def test_held_new_tab_cannot_be_claimed(tmp_path):
    s, first = _connected(tmp_path)
    opened = _tab()
    s._target_ids[opened] = "opened"
    other = Path(s._lease_file("opened"))
    other.write_text(json.dumps({"owner": "peer", "pid": os.getpid(), "session": "peer"}))
    s._context.new_page = AsyncMock(return_value=opened)
    with pytest.raises(NotReady, match="held"):
        await s.new_page()
    assert s._focus is first
    assert opened not in s._mine and "opened" not in s._leased
    assert not Path(s._opened_dir(), "opened").exists()
    assert other.exists()


@pytest.mark.asyncio
async def test_terminal_stream_refuses_open_before_dispatch(tmp_path):
    s, _ = _connected(tmp_path)
    s._end_stream("closed")
    s._context.new_page = AsyncMock(return_value=_tab())
    with pytest.raises(NotReady, match="opening"):
        await s.new_page()
    s._context.new_page.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [True, False])
async def test_missing_identity_never_turns_into_an_unleased_tab(tmp_path, slow):
    s, first = _connected(tmp_path)
    opened = _tab()
    s._context.new_page = AsyncMock(return_value=opened)
    s.nav_timeout = 10
    job = asyncio.get_running_loop().create_future()
    if not slow:
        job.set_result(None)
    s._target_jobs[opened] = job
    try:
        with pytest.raises(NotReady, match="target"):
            await asyncio.wait_for(s.new_page(), 2)
        assert s._focus is first and opened not in s._mine
        assert not job.cancelled()
    finally:
        job.cancel()


@pytest.mark.asyncio
async def test_open_budget_includes_the_driver_call_and_cleans_up(tmp_path):
    s, first = _connected(tmp_path)
    s.nav_timeout = 200
    entered, drained = asyncio.Event(), asyncio.Event()

    async def blocked():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    s._context.new_page = blocked
    with pytest.raises(NotReady, match="opening"):
        await asyncio.wait_for(s.new_page(), 5)
    assert entered.is_set() and drained.is_set()
    assert s._focus is first and not list(Path(s._opening_dir()).iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_cancel_after_chrome_creates_a_tab_preserves_previous_selection(tmp_path, driver, monkeypatch):
    from hutch import Pool

    async with Pool(base_dir=str(tmp_path)) as pool:
        s = await pool.create("reader", private=True, headless=True, driver=driver)
        first = s._require_page()
        await first.set_content("<title>Original</title>")
        entered, release = asyncio.Event(), asyncio.Event()
        target_id = s.target_id
        created = []

        async def identify(page):
            if page is not first:
                created.append(page)
                entered.set()
                await release.wait()
            return await target_id(page)

        monkeypatch.setattr(s, "target_id", identify)
        task = asyncio.create_task(s.new_page())
        try:
            await asyncio.wait_for(entered.wait(), 10)
            tab, = created
            job = s._target_jobs[tab]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await asyncio.wait_for(asyncio.shield(job), 10)
        assert s._target_ids[tab] != s._target_ids[first]
        assert s._require_page() is first
        assert (await s.page_state())["title"] == "Original"
        assert len(await s.pages()) == 2
        await tab.close()
        assert len(await s.pages()) == 1
