"""Selection is by the target on this connection. Discovery belongs to the whole session."""

import asyncio
from collections import defaultdict
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Pool, Session
from hutch.errors import NotReady
from hutch.events import EventLog


def _tabs(tmp_path):
    s = Session("local", str(tmp_path), headless=True)
    s._context = Mock()
    first, second = s._pages = [Mock(is_closed=Mock(return_value=False)) for _ in range(2)]
    s._focus = first
    s._target_ids[first] = "known"
    s._agent_pages.update(s._pages)
    for page in s._pages:
        page.wait_for_load_state = AsyncMock()
    return s, first, second


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, True, 0, "", "  "])
async def test_a_missing_id_never_selects_an_unidentified_page(tmp_path, value):
    s, first, second = _tabs(tmp_path)
    with pytest.raises(ValueError, match="target"):
        await s.use_tab(value)
    assert s._focus is first and second not in s._mine


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cancel", "timeout", "disconnect"])
async def test_abandoning_lookup_leaves_the_shared_job_running(tmp_path, monkeypatch, end):
    s, first, other = _tabs(tmp_path)
    lookup = s._target_jobs[other] = asyncio.get_running_loop().create_future()
    if end == "timeout":
        monkeypatch.setattr("hutch.session._ATTACH_READY_TIMEOUT", 0.01)
    select = asyncio.create_task(s.use_tab("unknown"))
    try:
        await asyncio.sleep(0)
        if end == "cancel":
            select.cancel()
        if end == "disconnect":
            s._end_stream("disconnected")
        with pytest.raises(asyncio.CancelledError if end == "cancel" else NotReady):
            await asyncio.wait_for(select, 1)
        assert not lookup.done()
        assert s._focus is first and other not in s._mine
    finally:
        lookup.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_known_target_does_not_wait_for_unrelated_tabs(tmp_path, pending):
    s, first, other = _tabs(tmp_path)
    lookup = s._target_jobs[other] = asyncio.get_running_loop().create_future()
    if not pending:
        lookup.cancel()
    try:
        assert await asyncio.wait_for(s.use_tab("known"), 1) is first
    finally:
        lookup.cancel()


@pytest.mark.asyncio
async def test_the_same_id_on_a_new_connection_is_a_different_target(tmp_path):
    s, _, old = _tabs(tmp_path)
    other, new, _ = _tabs(tmp_path)
    lookup = s._target_jobs[old] = asyncio.get_running_loop().create_future()
    selection = asyncio.create_task(s.use_tab("wanted"))
    await asyncio.sleep(0)
    s.events, s._context = EventLog(), other._context
    s._focus, s._pages = new, [new]
    s._target_ids[new] = "wanted"
    lookup.set_result(None)
    with pytest.raises(NotReady):
        await selection
    assert s._focus is new and new not in s._mine


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["cancel", "ready", "closed", "crash", "disconnect", "replaced", "focus"])
async def test_selection_is_committed_only_on_the_same_live_tab(tmp_path, end):
    s, first, target = _tabs(tmp_path)
    s._target_ids[target] = "wanted"
    listeners, entered = defaultdict(list), asyncio.Event()
    target.on.side_effect = lambda kind, cb: listeners[kind].append(cb)
    target.remove_listener.side_effect = lambda kind, cb: listeners[kind].remove(cb)

    async def not_ready(*args, **kwargs):
        entered.set()
        raise TimeoutError

    target.wait_for_load_state = not_ready
    selecting = asyncio.create_task(s.use_tab("wanted"))
    await asyncio.wait_for(entered.wait(), 2)
    if end == "cancel":
        selecting.cancel()
    elif end == "disconnect":
        s._end_stream("disconnected")
    else:
        if end == "closed":
            target.is_closed.return_value = True
        if end == "replaced":
            s._target_ids[target] = "other"
        if end == "focus":
            s._focus = None
        event = {"closed": "close", "crash": "crash"}.get(end, "domcontentloaded")
        for cb in list(listeners[event]):
            cb(target)
    if end == "ready":
        assert await asyncio.wait_for(selecting, 1) is target
        assert s._focus is target
    else:
        with pytest.raises(asyncio.CancelledError if end == "cancel" else NotReady):
            await asyncio.wait_for(selecting, 1)
        assert s._focus is (None if end == "focus" else first) and "wanted" not in s._leased
    assert not any(listeners.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_cancel_while_a_deferred_script_holds_the_document(tmp_path, monkeypatch, driver):
    from aiohttp import web

    loading, release = asyncio.Event(), asyncio.Event()

    async def document(request):
        return web.Response(text='<title>Loading</title><script defer src="/late"></script>', content_type="text/html")

    async def script(request):
        loading.set()
        await release.wait()
        return web.Response(text="document.title='Ready'", content_type="application/javascript")

    app = web.Application()
    app.add_routes([web.get("/", document), web.get("/late", script)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with Pool(base_dir=str(tmp_path / "profiles")) as pool:
            s = await pool.create("local", headless=True, private=True, driver=driver)
            page = s._require_page()
            tid = await s.target_id()
            await page.goto(f"http://127.0.0.1:{runner.addresses[0][1]}/", wait_until="commit")
            await asyncio.wait_for(loading.wait(), 5)

            def counts():
                return {kind: len(page._impl_obj.listeners(kind)) for kind in ("close", "crash", "domcontentloaded")}

            entered = asyncio.Event()
            native = page.wait_for_load_state

            async def signal(*args, **kwargs):
                entered.set()
                return await native(*args, **kwargs)

            monkeypatch.setattr(page, "wait_for_load_state", signal)
            before = counts()
            try:
                for _ in range(5):
                    entered.clear()
                    pending = asyncio.create_task(s.use_tab(tid))
                    await asyncio.wait_for(entered.wait(), 5)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                assert counts() == before
                entered.clear()
                selected = asyncio.create_task(s.use_tab(tid))
                await asyncio.wait_for(entered.wait(), 5)
                assert not selected.done()
                release.set()
                assert await asyncio.wait_for(selected, 5) is page
                assert await page.title() == "Ready" and counts() == before
            finally:
                release.set()
    finally:
        release.set()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unrelated_lookup", "lost_during_lookup", "reidentified", "disconnected"])
async def test_history_reads_only_the_requested_live_target(tmp_path, change):
    s, page, other = _tabs(tmp_path)
    channel = AsyncMock()
    s._context.new_cdp_session = AsyncMock(return_value=channel)
    lookup = s._target_jobs[other] = asyncio.get_running_loop().create_future()
    if change != "unrelated_lookup":
        lookup.set_result(None)

    async def answer(method):
        if method == "Target.getTargetInfo":
            s._end_stream("context_lost")
            return {"targetInfo": {"targetId": "stale"}}
        assert method == "Page.getNavigationHistory"
        if change == "reidentified":
            s._target_ids[page] = "different"
        if change == "disconnected":
            s._end_stream("disconnected")
        return {"currentIndex": 0, "entries": []}

    channel.send.side_effect = answer
    try:
        if change == "unrelated_lookup":
            assert (await s.history(target_id="known", timeout=1))["target_id"] == "known"
            assert not lookup.done()
        elif change == "lost_during_lookup":
            with pytest.raises(NotReady):
                await s.history(tab_index=1)
            assert other not in s._target_ids
            channel.send.assert_awaited_once_with("Target.getTargetInfo")
        else:
            with pytest.raises(NotReady):
                await s.history(target_id="known")
        channel.detach.assert_awaited_once()
    finally:
        lookup.cancel()


@pytest.mark.asyncio
async def test_ready_timeout_still_accepts_the_confirmed_live_tab(tmp_path, monkeypatch):
    s, _, tab = _tabs(tmp_path)
    s._target_ids[tab] = "known2"
    tab.wait_for_load_state.side_effect = TimeoutError
    monkeypatch.setattr("hutch.session._ATTACH_READY_TIMEOUT", 0.01)
    assert await s.use_tab("known2") is tab
    assert s._focus is tab and not s._disconnect_waiters
    assert tab.on.call_count == tab.remove_listener.call_count


@pytest.mark.asyncio
@pytest.mark.parametrize("abort", ["cancel", "disconnect"])
async def test_unresponsive_driver_cannot_hold_selection_cleanup(tmp_path, abort):
    s, first, other = _tabs(tmp_path)
    s._target_ids[other] = "other"
    started, release, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        try:
            await release.wait()
        finally:
            returned.set()

    other.wait_for_load_state = stalled
    pending = asyncio.create_task(s.use_tab("other"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        if abort == "cancel":
            pending.cancel()
            await asyncio.sleep(0)
            pending.cancel()
        else:
            s._end_stream("disconnected")
        done, _ = await asyncio.wait({pending}, timeout=2)
        assert pending in done
        with pytest.raises(asyncio.CancelledError if abort == "cancel" else NotReady):
            await pending
        assert returned.is_set() and s._focus is first
        assert not s._disconnect_waiters
        assert other.on.call_count == other.remove_listener.call_count
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
