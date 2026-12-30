"""A network wait belongs to one tab and one connection, through the optional response body."""

import asyncio
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web

from hutch import Pool, Session
from hutch import driver as drivers
from hutch.errors import NotReady

pytestmark = pytest.mark.asyncio


class _Page:
    def __init__(self):
        self.listeners = defaultdict(list)

    def on(self, name, fn):
        self.listeners[name].append(fn)

    def remove_listener(self, name, fn):
        self.listeners[name].remove(fn)

    def emit(self, name, value=None):
        for fn in tuple(self.listeners[name]):
            fn(value)

    def is_closed(self):
        return False


def _setup(tmp_path):
    session = Session("local", str(tmp_path), headless=True, capture=False)
    page = _Page()
    session._context = Mock()
    session._require_page = Mock(return_value=page)
    return session, page


def _response(path="/item"):
    return SimpleNamespace(url="http://127.0.0.1" + path, status=200, headers={}, request=object(),
                           body=AsyncMock(return_value=b"receipt"))


@pytest.mark.parametrize("end", ["cancel", "disconnect", "close", "crash"])
@pytest.mark.parametrize("which", ["request", "response"])
async def test_wait_ends_even_if_the_driver_never_closes(tmp_path, which, end):
    session, page = _setup(tmp_path)
    observer = Mock()
    page.on(which, observer)
    call = getattr(session, "wait_for_" + which)
    waiting = asyncio.create_task(call("*/item", timeout=0))
    await asyncio.sleep(0)
    if end == "cancel":
        waiting.cancel()
        waiting.cancel()
    elif end == "disconnect":
        session._end_stream("disconnected")
    else:
        page.emit(end)
    with pytest.raises(asyncio.CancelledError if end == "cancel" else NotReady):
        await asyncio.wait_for(waiting, 2)
    assert not session._disconnect_waiters
    page.emit(which, _response())
    observer.assert_called_once()
    page.remove_listener(which, observer)
    assert not any(page.listeners.values())


@pytest.mark.parametrize("timeout", [-1, float("nan"), float("inf"), True])
async def test_invalid_network_budget_installs_no_listener(tmp_path, timeout):
    session, page = _setup(tmp_path)
    with pytest.raises(ValueError, match="timeout"):
        await session.wait_for_request("*", timeout=timeout)
    assert not page.listeners and not session._disconnect_waiters


async def test_partial_subscription_failure_and_concurrent_observer(tmp_path, monkeypatch):
    session, page = _setup(tmp_path)
    survivor = asyncio.create_task(session.wait_for_response("*/item"))
    await asyncio.sleep(0)
    original = page.on

    def interrupted(event, callback):
        if event == "requestfailed":
            raise RuntimeError("interrupted setup")
        original(event, callback)

    monkeypatch.setattr(page, "on", interrupted)
    with pytest.raises(RuntimeError, match="interrupted setup"):
        await session.wait_for_response("*/item", body=True)
    page.emit("response", _response())
    page.emit("close")
    assert (await asyncio.wait_for(survivor, 2))["status"] == 200
    assert not any(page.listeners.values()) and not session._disconnect_waiters


async def test_response_body_is_bound_to_the_first_matching_request(tmp_path):
    session, page = _setup(tmp_path)
    first, other = _response(), _response()
    wait = asyncio.create_task(session.wait_for_response("*/item", body=4))
    await asyncio.sleep(0)
    page.emit("response", _response("/before"))
    page.emit("response", first)
    page.emit("response", other)
    page.emit("requestfinished", other.request)
    await asyncio.sleep(0)
    assert not wait.done()
    first.body.assert_not_called()
    page.emit("requestfinished", first.request)
    page.emit("requestfailed", first.request)
    result = await asyncio.wait_for(wait, 2)
    assert result["body"] == "rece" and result["body_truncated"] is True
    first.body.assert_awaited_once_with()
    other.body.assert_not_called()
    assert not any(page.listeners.values()) and not session._disconnect_waiters


@pytest.mark.parametrize("end", ["cancel", "close", "disconnect", "timeout", "failed", "error", "driver_cancel"])
async def test_an_unfinished_body_never_escapes_its_budget(tmp_path, end):
    session, page = _setup(tmp_path)
    response = _response()
    entered, retired = asyncio.Event(), asyncio.Event()

    async def read():
        entered.set()
        try:
            if end == "error":
                raise RuntimeError("private driver diagnostic")
            if end == "driver_cancel":
                raise asyncio.CancelledError
            await asyncio.Future()
        finally:
            retired.set()

    response.body.side_effect = read
    baseline = asyncio.all_tasks()
    waiting = asyncio.create_task(session.wait_for_response("*/item", body=True, timeout=50 if end == "timeout" else 0))
    await asyncio.sleep(0)
    page.emit("response", response)
    if end == "failed":
        page.emit("requestfailed", response.request)
    elif end != "timeout":
        page.emit("requestfinished", response.request)
        await asyncio.wait_for(entered.wait(), 2)
        if end == "cancel":
            waiting.cancel()
        elif end == "disconnect":
            session._end_stream("detached")
        elif end == "close":
            page.emit("close")
    if end == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await waiting
    else:
        result = await asyncio.wait_for(waiting, 2)
        assert result["status"] == 200 and "body" not in result
        assert result["body_error"] and "private" not in result["body_error"]
        if end == "driver_cancel":
            assert "timed out" not in result["body_error"]
    if end in ("failed", "timeout"):
        response.body.assert_not_called()
    else:
        assert retired.is_set()
    assert not any(page.listeners.values()) and not session._disconnect_waiters
    assert not asyncio.all_tasks() - baseline


@pytest.mark.parametrize("driver", ["playwright", "patchright"])
async def test_cancel_timeout_then_receive_on_the_same_tab(tmp_path, driver):
    async def home(request):
        return web.Response(text='<title>Local</title><link rel="icon" href="data:,">', content_type="text/html")

    async def send(request):
        assert await request.text() == "draft"
        raise web.HTTPSeeOther("/receipt")

    async def receipt(request):
        return web.Response(text="recorded")

    app = web.Application()
    app.add_routes([web.get("/", home), web.post("/send", send), web.get("/receipt", receipt)])
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        async with Pool(base_dir=str(tmp_path / "browser")) as pool:
            s = await pool.create("wait", private=True, headless=True, driver=driver)
            await s.goto(url + "/")
            page = s._require_page()

            def counts():
                events = ("request", "response", "requestfinished", "requestfailed", "close", "crash")
                return {event: len(page._impl_obj.listeners(event)) for event in events}

            original = counts()
            for kind in ("request", "response"):
                call = getattr(s, "wait_for_" + kind)
                waiting = asyncio.create_task(call("*/never", timeout=30000))
                await asyncio.sleep(0)
                assert counts()[kind] > original[kind]
                waiting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiting
                assert counts() == original
                with pytest.raises(drivers.TIMEOUTS) as failure:
                    await call("*/never", timeout=5)
                assert type(failure.value).__module__.split(".")[0] == driver
                assert counts() == original
            request, redirect, reply, _ = await asyncio.gather(
                s.wait_for_request("*/send"),
                s.wait_for_response("*/send"),
                s.wait_for_response("*/receipt", body=True),
                s.evaluate("void fetch('/send', {method:'POST', body:'draft'})"),
            )
            assert request["method"] == "POST" and request["post_data"] == "draft"
            assert redirect["status"] == 303 and "body" not in redirect
            assert reply["url"] == url + "/receipt" and reply["body"] == "recorded"
            assert counts() == original and not s._disconnect_waiters
            pending = asyncio.create_task(s.wait_for_response("*/absent", timeout=0, body=True))
            await asyncio.sleep(0)
            assert counts()["response"] > original["response"]
            await page.close()
            with pytest.raises(NotReady):
                await asyncio.wait_for(pending, 5)
            assert not s._disconnect_waiters
            assert all(n <= original[event] for event, n in counts().items())
    finally:
        await runner.cleanup()
