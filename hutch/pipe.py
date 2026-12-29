"""A browser that only the program that started it can drive.

A debugging port has no password: every program of the computer can find it, and with it read a signed-in profile or act
in it. Chrome can listen on a pair of pipes instead, which only the process that made them holds. A driver wants an
address, though, and the hold on page loads a connection of its own. So this passes the pipes on at a loopback address
with a long random secret in it, which is kept in memory and never written anywhere. Every connection gets a DevTools
session of its own and doesn't see the others.
"""

import asyncio
import contextlib
import hmac
import itertools
import json
import os
import queue
import re
import secrets
import threading

# Chrome writes the id first and the session last, so a long message need not be taken apart
_ID = re.compile(rb'\{"id":(\d+),')
_SESSION = re.compile(rb',"sessionId":"([0-9A-Fa-f]+)"\}\Z')
_CHUNK = 1 << 20

# run in the new process: Chrome reads commands from descriptor 3 and writes to 4. Not a preexec_fn, because Python's
# own error pipe can lie on one of them there
CHILD = """import os, sys, fcntl
take, give = (fcntl.fcntl(int(fd), fcntl.F_DUPFD, 10) for fd in sys.argv[1:3])
os.dup2(take, 3); os.dup2(give, 4)
os.closerange(5, 256)
os.execv(sys.argv[3], sys.argv[3:])"""


class Relay:
    def __init__(self, reader, writer):
        """``reader`` is the descriptor Chrome's messages come from, ``writer`` the one it takes commands from."""
        self._reader, self._writer = reader, writer
        self._out = queue.SimpleQueue()
        self._numbers = itertools.count(1)
        self._waiting = {}   # number on the pipe: (connection, the number its client gave)
        self._sessions = {}  # DevTools session: the connection it belongs to
        self._clients = set()
        self._runner = None
        self.url = None
        self.gone = False

    async def start(self):
        from aiohttp import web
        self._loop = asyncio.get_running_loop()
        self._path = "/" + secrets.token_urlsafe(32)
        self._runner = web.ServerRunner(web.Server(self._connected, access_log=None))  # it would write the secret
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"ws://127.0.0.1:{site._server.sockets[0].getsockname()[1]}{self._path}"
        for work in (self._read, self._write):
            threading.Thread(target=work, name="hutch-pipe", daemon=True).start()
        return self

    async def stop(self):
        """Ends every connection and lets go of the pipes, which closes a browser that still runs."""
        self._out.put(None)
        self._ended()
        for client in list(self._clients):
            await client.socket.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def call(self, method, params=None, session=None, timeout=10.0):
        answer = self._loop.create_future()
        number = self._send(None, answer, method, params or {}, session)
        try:
            return await asyncio.wait_for(answer, timeout)
        finally:
            self._waiting.pop(number, None)

    # --- the pipes, each in a thread: Windows has no other way to wait for them ---

    def _read(self):
        kept = bytearray()
        try:
            while chunk := os.read(self._reader, _CHUNK):
                start = len(kept)
                kept += chunk
                if (end := kept.rfind(b"\0", start)) >= 0:
                    messages = bytes(kept[:end]).split(b"\0")
                    del kept[:end + 1]
                    self._loop.call_soon_threadsafe(self._arrived, messages)
        except (OSError, RuntimeError):  # RuntimeError: the program's loop has ended
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(self._reader)
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._ended)

    def _write(self):
        try:
            while (message := self._out.get()) is not None:
                left = memoryview(message + b"\0")
                while left:
                    left = left[os.write(self._writer, left):]
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                os.close(self._writer)

    def _ended(self):
        self.gone = True
        for client, answer in self._waiting.values():
            if client is None and not answer.done():
                answer.set_exception(ConnectionError("the browser is gone"))
        self._waiting.clear()
        for client in self._clients:
            client.out.put_nowait(None)

    # --- between them ---

    def _send(self, client, number, method, params, session):
        if self.gone:
            raise ConnectionError("the browser is gone")
        mine = next(self._numbers)
        message = {"id": mine, "method": method, "params": params}
        if session:
            message["sessionId"] = session
        payload = json.dumps(message, separators=(",", ":")).encode()
        self._waiting[mine] = (client, number)
        self._out.put(payload)
        return mine

    def _arrived(self, messages):
        for message in messages:
            if message.startswith(b'{"method":"Target.'):  # may say that a session begins or ends
                self._own(json.loads(message))
            tail = _SESSION.search(message, max(0, len(message) - 80))
            session = tail[1].decode() if tail else None
            head = _ID.match(message)
            if head:
                client, number = self._waiting.pop(int(head[1]), (None, None))
                if client is None:
                    self._answer(number, message)
                    continue
                message = b'{"id":%d,' % number + message[head.end():]
                tail = _SESSION.search(message, max(0, len(message) - 80)) if tail else None
            else:
                client = self._sessions.get(session)
            if client is None:
                continue
            if session == client.session and tail:
                message = message[:tail.start()] + b"}"
            client.out.put_nowait(message)

    @staticmethod
    def _answer(future, message):
        if future is None or future.done():
            return
        data = json.loads(message)
        if "error" in data:
            future.set_exception(RuntimeError(data["error"].get("message", "cdp error")))
        else:
            future.set_result(data.get("result", {}))

    def _own(self, event):
        about = event["params"].get("sessionId")
        if event["method"] == "Target.attachedToTarget":
            owner = self._sessions.get(event.get("sessionId"))
            if owner is not None:
                self._sessions[about] = owner
        elif event["method"] == "Target.detachedFromTarget":
            self._sessions.pop(about, None)

    # --- the address ---

    async def _connected(self, request):
        from aiohttp import web
        if self.gone or "Origin" in request.headers or not hmac.compare_digest(request.path.encode(), self._path.encode()):
            return web.Response(status=404)
        client = _Client(web.WebSocketResponse(max_msg_size=0, compress=False))
        await client.socket.prepare(request)
        client.session = (await self.call("Target.attachToBrowserTarget"))["sessionId"]
        self._sessions[client.session] = client
        self._clients.add(client)
        sending = asyncio.ensure_future(client.send())
        try:
            async for message in client.socket:
                data = json.loads(message.data)
                self._send(client, data["id"], data["method"], data.get("params", {}), data.get("sessionId") or client.session)
        except ConnectionError:
            pass
        finally:
            sending.cancel()
            self._clients.discard(client)
            self._sessions = {s: c for s, c in self._sessions.items() if c is not client}
            self._waiting = {n: w for n, w in self._waiting.items() if w[0] is not client}
            if not self.gone:
                with contextlib.suppress(Exception):
                    await self.call("Target.detachFromTarget", {"sessionId": client.session})
        return client.socket


class _Client:
    def __init__(self, socket):
        self.socket, self.session, self.out = socket, None, asyncio.Queue()

    async def send(self):
        """Passes messages on in order; the end of the browser closes the connection."""
        with contextlib.suppress(ConnectionError):
            while (message := await self.out.get()) is not None:
                await self.socket.send_str(message.decode("utf-8", "replace"))
        await self.socket.close()
