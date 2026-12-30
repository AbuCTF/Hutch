"""Disconnects fence old driver notifications without deleting completed evidence."""

import asyncio
import inspect
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session
from hutch.events import EventLog


class Source:
    url = "http://127.0.0.1/"

    def __init__(self):
        self.listeners = defaultdict(list)

    def on(self, key, callback):
        self.listeners[key].append(callback)

    def remove_listener(self, key, callback):
        self.listeners[key].remove(callback)

    def is_closed(self):
        return False

    async def emit(self, event, value):
        for handler in list(self.listeners[event]):
            action = handler(value)
            if inspect.isawaitable(action):
                await action


def _page():
    page, cdp = Source(), Source()
    cdp.send = AsyncMock()
    cdp.detach = AsyncMock()
    page.context = SimpleNamespace(new_cdp_session=AsyncMock(return_value=cdp))
    return page, cdp


def _exchange():
    request = Mock(url=Source.url, method="GET", headers={}, resource_type="document",
                   post_data=None, redirected_from=None, frame=None, timing={}, sizes=AsyncMock(return_value={}))
    response = SimpleNamespace(request=request, url=request.url, status=200, from_service_worker=False,
                               headers={"content-type": "text/html"}, body=AsyncMock(return_value=b"old"),
                               server_addr=AsyncMock(return_value=None), headers_array=AsyncMock(return_value=[]))
    return request, response


def _restart(s):
    s._end_stream("disconnected")
    s.events = EventLog(start=s.events.last)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["console", "log", "frame", "socket", "request", "finished", "response"])
async def test_old_stream_cannot_deliver_after_reconnect(tmp_path, kind):
    s = Session("local", str(tmp_path))
    ctx = s.context
    old, log = _page()
    s._watch(old)
    await asyncio.sleep(0)
    ws = Source()
    await old.emit("websocket", ws)
    await old.emit("console", SimpleNamespace(type="log", text="before", location={}))
    before = ctx.cursor
    req, reply = _exchange()
    source, event, value = {
        "log": (log, "Log.entryAdded", {"entry": {"text": "late"}}),
        "console": (old, "console", SimpleNamespace(type="log", text="late", location={})),
        "frame": (ws, "framereceived", "late"),
        "socket": (old, "websocket", Source()),
        "request": (old, "request", req),
        "finished": (old, "requestfinished", req),
        "response": (old, "response", reply),
    }[kind]
    # The driver can queue callback work before disconnecting.
    delayed = tuple(source.listeners[event])
    assert delayed
    _restart(s)
    current, _ = _page()
    s._watch(current)
    await asyncio.sleep(0)
    seen = []
    ctx.subscribe(lambda kind, entry: seen.append(kind))
    for callback in delayed:
        action = callback(value)
        if inspect.isawaitable(action):
            await action
    assert not seen and ctx.cursor == before
    assert not ctx._pending and not ctx._finished_early
    assert not ctx.frames and s.events.last == 1
    await current.emit("console", SimpleNamespace(type="log", text="after", location={}))
    assert seen == ["console"]
    assert [entry.text for entry in ctx.console.all()] == ["before", "after"]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_read", [False, True])
async def test_body_delivery_cannot_cross_streams(tmp_path, during_read):
    s = Session("local", str(tmp_path))
    page, _ = _page()
    s._watch(page)
    await asyncio.sleep(0)
    request, response = _exchange()
    await page.emit("request", request)
    started, release = asyncio.Event(), asyncio.Event()

    async def read():
        started.set()
        await release.wait()
        return b"old"

    response.body = read
    receive, = page.listeners["response"]
    task = asyncio.create_task(receive(response))
    try:
        if during_read:
            await asyncio.wait_for(started.wait(), 2)
        _restart(s)
        observer = Mock()
        s.context.set_response_observer(observer)
    finally:
        release.set()
        await task
    assert not s.context.network and not s.context._answered
    assert not s.context._pending and not s.context.busy()
    observer.observe.assert_not_called()


@pytest.mark.asyncio
async def test_log_initialization_cannot_attach_to_the_next_stream(tmp_path):
    s = Session("local", str(tmp_path))
    page, log = _page()
    started, release = asyncio.Event(), asyncio.Event()

    async def connect(tab):
        started.set()
        await release.wait()
        return log

    page.context.new_cdp_session = connect
    s._watch(page)
    try:
        await asyncio.wait_for(started.wait(), 2)
        _restart(s)
    finally:
        release.set()
        await asyncio.sleep(0)
    await log.emit("Log.entryAdded", {"entry": {"text": "late"}})
    assert not s.context.console
    log.send.assert_not_awaited()
    log.detach.assert_awaited_once()


def test_queued_callback_remains_retired_when_driver_object_is_gone(tmp_path):
    import gc
    import weakref

    s = Session("local", str(tmp_path))
    page = Source()
    s.context.hook_page(page)
    receive, = page.listeners["console"]
    old = weakref.ref(page)
    del page
    gc.collect()
    assert old() is None
    _restart(s)
    receive(SimpleNamespace(type="log", text="late", location={}))
    assert not s.context.console


@pytest.mark.asyncio
async def test_disconnect_removes_only_hutch_capture_listeners(tmp_path):
    s = Session("local", str(tmp_path))
    page, ws = Source(), Source()
    other = Mock()
    page.on("console", other)
    s.context.hook_page(page)
    await page.emit("websocket", ws)
    _restart(s)
    assert page.listeners["console"] == [other]
    assert not any(handlers for key, handlers in page.listeners.items() if key != "console")
    assert not any(ws.listeners.values())
    assert not s.context._pages
    await page.emit("console", SimpleNamespace(type="log", text="new", location={}))
    other.assert_called_once()


@pytest.mark.asyncio
async def test_no_frame_can_arrive_after_socket_close(tmp_path):
    s = Session("local", str(tmp_path))
    page, _ = _page()
    ws = Source()
    s._watch(page)
    await asyncio.sleep(0)
    await page.emit("websocket", ws)
    await ws.emit("framereceived", "first")
    await ws.emit("close", ws)
    await ws.emit("framereceived", "late")
    await ws.emit("framesent", "late")
    assert len(s.context.frames) == 1
    assert s.websocket_log()[0]["frame_count"] == 1
