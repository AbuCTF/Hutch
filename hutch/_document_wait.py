"""Wait on one page, letting driver timers retire their own listeners."""

import asyncio
from contextlib import ExitStack

from . import driver
from ._tasks import drain
from .errors import NotReady, UsageError


async def wait(page, lost, state, timeout, *, url=None):
    if timeout is None:
        timeout = 30000
    if type(timeout) not in (int, float) or not 0 <= timeout < float("inf"):
        raise UsageError("timeout must be a finite nonnegative number of milliseconds")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout / 1000 if timeout else None
    changed = loop.create_future()
    loaded = False

    def wake(ready):
        nonlocal loaded
        loaded = ready
        if not changed.done():
            changed.set_result(None)

    def navigated(frame):
        if frame is page.main_frame:
            # A new navigation supersedes a load event even in the same loop turn.
            wake(False)

    def closed(*_):
        if not lost.done():
            lost.set_result(None)

    async def probe(milliseconds):
        # Patchright can leave a native timer and frame listeners behind if we
        # cancel it. Let it expire, with a separate guard for a stalled driver.
        native = (page.wait_for_url(url, timeout=milliseconds) if url is not None
                  else page.wait_for_load_state(state, timeout=milliseconds))
        task = asyncio.create_task(asyncio.wait_for(native, milliseconds / 1000 + 0.25))
        await drain(task)
        try:
            task.result()
        except driver.TIMEOUTS + (asyncio.TimeoutError,):
            return False
        except driver.ERRORS:
            if not lost.done() and not page.is_closed():
                raise
            return False
        return True

    with ExitStack() as cleanup:
        def listen(kind, callback):
            page.on(kind, callback)
            cleanup.callback(page.remove_listener, kind, callback)

        listen("close", closed)
        listen("crash", closed)
        listen("framenavigated", navigated)
        has_event = state in ("load", "domcontentloaded")
        if has_event:
            listen(state, lambda *_: wake(True))
        # Check cached state after subscribing, including events just before this call.
        interval = 1
        while not lost.done() and not page.is_closed():
            if await probe(interval) and not lost.done() and not changed.done():
                return
            if lost.done() or page.is_closed():
                break
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0:
                break
            if not has_event:
                # No public networkidle event. Keep the driver's own definition
                # and bound the lifetime of its event wait on cancellation.
                interval = 200 if remaining is None else min(200, max(1, remaining * 1000))
                changed = loop.create_future()
                continue
            await asyncio.wait({changed, lost}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if not changed.done() or lost.done():
                break
            if loaded and url is None:
                return
            # Reapply the driver's URL matcher on a main-frame navigation or load.
            changed = loop.create_future()
        if lost.done() or page.is_closed():
            raise NotReady("the tab or connection ended during the wait. Check the open tabs.")
        what = "a matching URL" if url is not None else "the document load state"
        raise driver.timeout_error(page, f"Timed out after {timeout} ms waiting for {what}.")
