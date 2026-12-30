"""Document waits should have no listeners left on cancellation or target loss."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from hutch import Pool, Session
from hutch import driver as drivers
from hutch.errors import NotReady

pytestmark = pytest.mark.asyncio


def _session(root):
    session = Session("local", str(root), headless=True, capture=False)
    session._context = Mock()
    page = Mock(url="about:blank", is_closed=Mock(return_value=False))
    session._pages = [page]
    session._focus = page
    session._active_page = lambda: session._focus
    session.page_state = AsyncMock(return_value={"title": "other tab", "url": page.url})
    return session, page


@pytest.mark.parametrize("stage", ["wait", "read"])
@pytest.mark.parametrize("kind", ["load", "url"])
async def test_wait_does_not_report_a_replacement_tab(tmp_path, stage, kind):
    session, page = _session(tmp_path)

    async def switch(*args, **kwargs):
        session._focus = Mock(url=page.url, is_closed=Mock(return_value=False))
        session._pages.append(session._focus)
        return {"url": page.url, "title": "replacement"}

    page.wait_for_load_state = page.wait_for_url = AsyncMock(side_effect=switch if stage == "wait" else None)
    if stage == "read":
        session.page_state.side_effect = switch
    with pytest.raises(NotReady, match="tab"):
        if kind == "url":
            await session.wait_for(url=page.url)
        else:
            await session.wait_for_load_state()
    if stage == "wait":
        session.page_state.assert_not_awaited()
    assert not session._disconnect_waiters


@pytest.mark.parametrize("kind", ["load", "networkidle", "url"])
async def test_disconnect_even_if_native_timer_never_returns(tmp_path, kind):
    session, page = _session(tmp_path)
    started, retired = asyncio.Event(), asyncio.Event()

    async def stalled(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            retired.set()

    page.wait_for_load_state = page.wait_for_url = stalled
    work = session.wait_for(url="**/later") if kind == "url" else session.wait_for_load_state(kind)
    pending = asyncio.create_task(work)
    await asyncio.wait_for(started.wait(), 2)
    session._end_stream("disconnected")
    with pytest.raises(NotReady):
        await asyncio.wait_for(pending, 2)
    assert retired.is_set() and not session._disconnect_waiters
    assert page.on.call_count == page.remove_listener.call_count
    session.page_state.assert_not_awaited()


@pytest.mark.parametrize("kind", ["load", "url"])
async def test_new_navigation_supersedes_ready_notification_in_same_turn(tmp_path, kind):
    session, page = _session(tmp_path)
    listeners = {}
    page.on.side_effect = lambda name, fn: listeners.update({name: fn})
    page.remove_listener.side_effect = lambda name, fn: listeners.pop(name)
    seen = []

    async def probe(*args, **kwargs):
        seen.append(page.url)
        if len(seen) == 1:
            listeners["load"](page)
            page.url = "about:blank#other"
            if "framenavigated" in listeners:
                listeners["framenavigated"](page.main_frame)
            return
        raise TimeoutError

    page.wait_for_load_state = page.wait_for_url = probe
    with pytest.raises(drivers.TIMEOUTS):
        if kind == "url":
            await session.wait_for(url="about:blank", timeout=100)
        else:
            await session.wait_for_load_state(timeout=100)
    assert not listeners and not session._disconnect_waiters
    session.page_state.assert_not_awaited()


async def test_close_drains_a_popup_report_waiting_for_commit(tmp_path):
    session, page = _session(tmp_path)
    session._is_agent_page = lambda _: False
    entered, release, retired = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_commit(*args, **kwargs):
        entered.set()
        try:
            await release.wait()
        finally:
            retired.set()

    popup = Mock(url="about:blank", is_closed=Mock(return_value=False), wait_for_load_state=hold_commit)
    baseline = asyncio.all_tasks()
    session._follow_popup(page, popup)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(session.close(), 2)
        assert retired.is_set()
        assert not session.events.since(0, {"popup"})
        assert not session._disconnect_waiters and not asyncio.all_tasks() - baseline
    finally:
        release.set()
        await asyncio.gather(*(asyncio.all_tasks() - baseline), return_exceptions=True)


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_repeated_cancellation_then_real_load_and_history_change(tmp_path, driver, monkeypatch):
    loading, release = asyncio.Event(), asyncio.Event()

    async def home(request):
        return web.Response(text='<title>Held</title><link rel="icon" href="data:,"><script defer src="/late"></script>',
                            content_type="text/html")

    async def script(request):
        loading.set()
        await release.wait()
        return web.Response(text="document.title='Ready'", content_type="text/javascript")

    app = web.Application()
    app.add_routes([web.get("/", home), web.get("/late", script)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
        async with Pool(base_dir=str(tmp_path / "browser")) as pool:
            session = await pool.create("wait", headless=True, private=True, driver=driver)
            page = session._require_page()
            await page.goto(url, wait_until="commit")
            await asyncio.wait_for(loading.wait(), 5)

            def counts():
                page_events = ("close", "crash", "framedetached", "framenavigated", "domcontentloaded", "load")
                frame = page.main_frame._impl_obj._event_emitter
                return [len(page._impl_obj.listeners(k)) for k in page_events] + [
                    len(frame.listeners(k)) for k in ("navigated", "loadstate")]

            entered = asyncio.Event()

            def trace(fn):
                async def call(*args, **kwargs):
                    entered.set()
                    return await fn(*args, **kwargs)

                return call

            monkeypatch.setattr(page, "wait_for_load_state", trace(page.wait_for_load_state))
            monkeypatch.setattr(page, "wait_for_url", trace(page.wait_for_url))
            before = counts()
            try:
                for kind in ("domcontentloaded", "load", "networkidle", "url", "settle"):
                    for _ in range(2):
                        entered.clear()
                        if kind == "url":
                            operation = session.wait_for(url="**/later", timeout=0)
                        elif kind == "settle":
                            operation = session._effect_settle(page, "load", 30000)
                        else:
                            operation = session.wait_for_load_state(kind, timeout=0)
                        pending = asyncio.create_task(operation)
                        await asyncio.wait_for(entered.wait(), 5)
                        assert not pending.done()
                        pending.cancel()
                        await asyncio.sleep(0)
                        pending.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await asyncio.wait_for(pending, 5)
                        assert counts() == before, kind
                        assert not session._disconnect_waiters
                for state in ("domcontentloaded", "load", "networkidle"):
                    with pytest.raises(drivers.TIMEOUTS) as exc:
                        await session.wait_for_load_state(state, timeout=10)
                    assert type(exc.value).__module__.split(".")[0] == driver
                    assert counts() == before
                entered.clear()
                ready = asyncio.create_task(session.wait_for_load_state("domcontentloaded"))
                await asyncio.wait_for(entered.wait(), 5)
                release.set()
                assert (await asyncio.wait_for(ready, 10))["title"] == "Ready"
                assert (await session.wait_for_load_state("load"))["title"] == "Ready"
                assert (await session.wait_for_load_state("networkidle"))["url"] == url
                entered.clear()
                later = asyncio.create_task(session.wait_for(url="**/later"))
                await asyncio.wait_for(entered.wait(), 5)
                await page.evaluate("history.pushState(null,'','/later')")
                assert (await asyncio.wait_for(later, 10))["url"] == url + "later"
                assert (await session.wait_for(url="**/later"))["title"] == "Ready"
                assert counts() == before and not session._disconnect_waiters
            finally:
                release.set()
    finally:
        release.set()
        await runner.cleanup()
