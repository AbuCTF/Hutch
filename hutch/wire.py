"""A DevTools connection of its own to a browser, next to the driver's, so that nothing else Hutch does can delay it."""

import asyncio
import contextlib
import json
import logging

_log = logging.getLogger(__name__)

TIMEOUT = 10.0


class Wire:
    """``on_event`` gets (method, params, session) of everything Chrome reports, and must not block. ``on_end`` is called
    once when the connection ends without close()."""

    def __init__(self, ws_url, on_event, on_end=None):
        self.ws_url, self._on_event, self._on_end = ws_url, on_event, on_end
        self._http = self._ws = self._reader = None
        self._answers = {}
        self._last = 0
        self._closed = False

    @property
    def alive(self):
        return self._ws is not None and not self._ws.closed and not self._closed

    async def open(self):
        import aiohttp
        self._http = aiohttp.ClientSession()
        try:
            self._ws = await self._http.ws_connect(self.ws_url, max_msg_size=0, autoping=True)
        except BaseException:
            await self.close()
            raise
        self._reader = asyncio.ensure_future(self._read())
        return self

    async def close(self):
        self._closed = True
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._reader is not None and self._reader is not asyncio.current_task():
            self._reader.cancel()
            await asyncio.wait({self._reader})
        if self._http is not None:
            await self._http.close()

    async def post(self, method, params=None, session=None):
        """Sends a command without waiting for its answer. Chrome carries out what one session sends in order."""
        self._last += 1
        message = {"id": self._last, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        await self._ws.send_json(message)
        return message["id"]

    async def send(self, method, params=None, session=None, timeout=TIMEOUT):
        """Sends a command and returns its answer. RuntimeError when Chrome refuses it."""
        answer = self._answers[self._last + 1] = asyncio.get_running_loop().create_future()  # post() takes this number
        number = self._last + 1
        try:
            await self.post(method, params, session)
            return await asyncio.wait_for(answer, timeout)
        finally:
            self._answers.pop(number, None)

    async def _read(self):
        try:
            async for message in self._ws:
                data = json.loads(message.data)
                if "id" not in data:
                    self._on_event(data["method"], data["params"], data.get("sessionId"))
                    continue
                answer = self._answers.get(data["id"])
                if answer is not None and not answer.done():
                    if "error" in data:
                        answer.set_exception(RuntimeError(data["error"].get("message", "cdp error")))
                    else:
                        answer.set_result(data.get("result", {}))
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception("a connection to the browser failed")
        finally:
            for answer in self._answers.values():
                if not answer.done():
                    answer.set_exception(ConnectionError("the connection to the browser ended"))
            if not self._closed:
                self._closed = True
                with contextlib.suppress(Exception):
                    await self._http.close()
                if self._on_end:
                    self._on_end()
