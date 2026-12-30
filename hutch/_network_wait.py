"""One matching request or response on one page, with a shared deadline."""

import asyncio
import fnmatch
from contextlib import ExitStack

from . import driver
from ._tasks import cancel_and_drain
from .errors import NotReady, UsageError


async def wait(page, lost, kind, url_glob, timeout, limit=0):
    if not isinstance(url_glob, str):
        raise UsageError("url_glob must be a string")
    if timeout is None:
        timeout = 30000
    if type(timeout) not in (int, float) or not 0 <= timeout < float("inf"):
        raise UsageError("timeout must be a finite nonnegative number of milliseconds")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout / 1000 if timeout else None
    matched = None
    ready = loop.create_future()

    async def until(future):
        remaining = None if deadline is None else max(0, deadline - loop.time())
        await asyncio.wait({future, lost}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)

    def receive(item):
        nonlocal matched
        if matched is None and not lost.done() and fnmatch.fnmatch(item.url, url_glob):
            matched = item
            if not limit:
                ready.set_result(True)

    def finish(request, success=True):
        if matched is not None and not ready.done() and request is matched.request:
            ready.set_result(success)

    def closed(*_):
        if not lost.done():
            lost.set_result(None)

    with ExitStack() as cleanup:
        def listen(event, callback):
            page.on(event, callback)
            cleanup.callback(page.remove_listener, event, callback)

        cleanup.callback(ready.cancel)
        listen("close", closed)
        listen("crash", closed)
        listen(kind, receive)
        if limit:
            # Subscribe before yielding. A cached response can finish in the very same turn.
            listen("requestfinished", finish)
            listen("requestfailed", lambda request: finish(request, False))
        await until(ready)
        if matched is None:
            if lost.done():
                raise NotReady(f"the tab or connection ended before the {kind}. Check the application state.")
            raise driver.timeout_error(page, f"Timed out after {timeout} ms waiting for a matching {kind}.")
        if kind == "request":
            return {"url": matched.url, "method": matched.method, "headers": dict(matched.headers),
                    "post_data": matched.post_data}
        out = {"url": matched.url, "status": matched.status, "headers": dict(matched.headers)}
        if not limit:
            return out

        # Keep a response already observed even if the transfer or the later body read fails.
        def interrupted():
            reason = ("tab or connection ended before response body" if lost.done()
                      else "timed out waiting for response body")
            return {**out, "body_error": reason}

        if ready.done() and not ready.result():
            return {**out, "body_error": "response transfer failed"}
        if not ready.done() or lost.done() or (deadline is not None and loop.time() >= deadline):
            return interrupted()
        reading = asyncio.create_task(matched.body())
        try:
            await until(reading)
            if not reading.done():
                return interrupted()
            if reading.cancelled() or reading.exception() is not None:
                return {**out, "body_error": "response body unavailable"}
            raw = reading.result()
            return {**out, "body": raw[:limit].decode("utf-8", "replace"), "body_truncated": len(raw) > limit}
        finally:
            await cancel_and_drain(reading)
