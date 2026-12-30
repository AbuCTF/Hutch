"""An opt-in session daemon: one long-lived process owns a Pool and serves ``hutch call`` over a unix
socket, so a Session's in-process state (secret masks, mouse position, element refs, scope blocks) persists
across calls instead of being rebuilt per process.

Off by default. ``HUTCH_DAEMON=1`` routes ``hutch call`` through the daemon (auto-starting it); ``HUTCH_NO_DAEMON=1``
is the hard off. A connection failure before dispatch falls back to the per-process path and is logged.
After a write attempt an unconfirmed reply stops the call. The daemon runs as the
operator, the same uid as ``hutch call`` today, and changes no scope or egress: every forwarded call runs the
same ``commands.call``, so redaction, the scope gate and every guard are identical. One live daemon owns a
base_dir (a lock names the holder on refusal); a session idle past the reap window is dropped unless a hunt set
a keepalive. Reaping closes an owned browser or detaches from an external one, leaving its profile in place.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import stat
import sys
import time
from dataclasses import dataclass

from ._tasks import cancel_and_drain, drain

log = logging.getLogger("hutch.daemon")

IDLE_REAP = 900.0          # drop a Session 15 min after its last call
KEEPALIVE_CAP = 7200.0     # a hunt may hold a Session warm for at most 2 h
_REAP_TICK = 30.0          # how often the reaper scans
_CONNECT_TIMEOUT = 5.0
_START_TIMEOUT = 8.0
# JSON bytes before the newline. Keep the existing request limit. A returned
# view or image can be substantially larger than the command that produced it.
_REQUEST_LIMIT = 64 * 1024
_REPLY_LIMIT = 8 * 1024 * 1024
_FRAME_TIMEOUT = 10.0
OUTCOME_UNKNOWN = ("daemon_outcome_unknown: the command may have run. "
                   "Check the page and any receipt before retrying.")


def runtime_dir():
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    path = os.path.join(base, "hutch")
    with contextlib.suppress(OSError):
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _key(base_dir):
    from hutch.pool import default_base_dir  # resolve None the same way Pool does, so both map to one socket
    return hashlib.sha1(os.path.abspath(base_dir or default_base_dir()).encode()).hexdigest()[:12]


def socket_path(base_dir=None):
    return os.path.join(runtime_dir(), f"daemon-{_key(base_dir)}.sock")


def lock_path(base_dir=None):
    return os.path.join(runtime_dir(), f"daemon-{_key(base_dir)}.lock")


def enabled():
    """Whether ``hutch call`` should route through the daemon (HUTCH_DAEMON set, HUTCH_NO_DAEMON not)."""
    if os.environ.get("HUTCH_NO_DAEMON"):
        return False
    return bool(os.environ.get("HUTCH_DAEMON"))


# --------------------------------------------------------------------- client

async def call(base_dir, session, cmd, kw, positional, *, tab=None, autostart=True):
    """Only an explicit ("fallback", None) before sending permits local dispatch.

    ("ok", result) delivers a receipt. Surface ("error", message) without repeating
    the command, including when a receipt is missing or cannot be confirmed.
    """
    try:
        req = {"op": "call", "session": session, "cmd": cmd, "kw": kw or {},
               "positional": list(positional or ()), "tab": tab}
        payload = json.dumps(req).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        return "error", "daemon_request_invalid: command not sent. Use JSON arguments."
    if len(payload) > _REQUEST_LIMIT:
        return "error", "daemon_request_too_large: command not sent. Reduce the request to 64 KiB."
    path = socket_path(base_dir)
    try:
        reader, writer = await _dial(path, base_dir, autostart=autostart)
    except Exception as exc:
        log.warning("hutch daemon unreachable (%s); running this call in-process", type(exc).__name__)
        return "fallback", None
    try:
        # Even a failed write cannot prove how much reached the other side.
        writer.write(payload + b"\n")
        await writer.drain()
        resp = json.loads(await reader.readuntil(b"\n"))
        if isinstance(resp, dict):
            if resp.get("ok") is True and "result" in resp:
                return "ok", resp["result"]
            if resp.get("ok") is False and isinstance(resp.get("error"), str):
                return "error", resp["error"] or "daemon call failed"
        return "error", OUTCOME_UNKNOWN
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, RuntimeError):
        return "error", OUTCOME_UNKNOWN
    finally:
        with contextlib.suppress(Exception):
            writer.close()
            await writer.wait_closed()


async def _dial(path, base_dir, *, autostart):
    async def connect():
        return await asyncio.wait_for(asyncio.open_unix_connection(path, limit=_REPLY_LIMIT), _CONNECT_TIMEOUT)

    try:
        return await connect()
    except (FileNotFoundError, ConnectionRefusedError):
        if not autostart:
            raise
    _spawn_daemon(base_dir)
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            return await connect()
        except (FileNotFoundError, ConnectionRefusedError):
            await asyncio.sleep(0.1)
    raise ConnectionError("daemon did not come up")


def _spawn_daemon(base_dir):
    import subprocess
    args = [sys.executable, "-m", "hutch"]
    if base_dir:
        args += ["--base-dir", base_dir]  # a global option -- before the subcommand
    args.append("daemon")
    # without this python would take a folder called hutch in the caller's folder for the program
    subprocess.Popen(args, env={**os.environ, "PYTHONSAFEPATH": "1"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     stdin=subprocess.DEVNULL, start_new_session=True)


# --------------------------------------------------------------------- server

def _remove_owned(path, original):
    """A restarted daemon or another file may already occupy the name."""
    with contextlib.suppress(FileNotFoundError):
        current = os.lstat(path)
        if stat.S_IFMT(current.st_mode) == stat.S_IFMT(original.st_mode) and os.path.samestat(original, current):
            os.unlink(path)


class _Lock:
    """One live daemon owns a base_dir. ``acquire`` returns the holder's pid if another live daemon has it."""

    def __init__(self, path):
        self.path = path
        self._fd = None

    def acquire(self):
        import fcntl
        if self._fd is not None:
            return str(os.getpid())
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                with contextlib.suppress(OSError):
                    held = os.read(fd, 32).strip()
                    if held.isdigit():
                        return held.decode("ascii")
                return "another daemon"
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, os.lstat(self.path)):
                raise OSError("daemon lock changed during startup")
            self._fd = fd
        finally:
            if self._fd is None:
                os.close(fd)
        try:
            record = str(os.getpid()).encode()
            os.ftruncate(fd, 0)
            if os.write(fd, record) != len(record):
                raise OSError("incomplete daemon ownership record")
            os.fsync(fd)
        except BaseException:
            self.release()
            raise
        return None

    def release(self):
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            # Keep the lock while removing its name. An opener that already
            # has the old descriptor rechecks its identity after flock.
            _remove_owned(self.path, os.fstat(fd))
        finally:
            os.close(fd)


async def _read_request(reader):
    """Read one complete frame, leaving the actual command outside the transfer timeout."""
    try:
        line = await asyncio.wait_for(reader.readuntil(b"\n"), _FRAME_TIMEOUT)
        request = json.loads(line)
        if isinstance(request, dict):
            return request, None
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None, None  # disconnected without sending anything
    except asyncio.TimeoutError:
        return None, "daemon_request_timeout: command not run. Send one complete request."
    except asyncio.LimitOverrunError:
        return None, "daemon_request_too_large: command not run. Reduce the request to 64 KiB."
    except (ValueError, RecursionError):
        pass
    return None, "daemon_request_invalid: command not run. Send a complete JSON object."


def _reply(response):
    try:
        payload = json.dumps(response, default=str).encode()
    except (TypeError, ValueError, OverflowError, RecursionError):
        payload = json.dumps({"ok": False, "error": "daemon_reply_invalid: the command returned a result that "
                              "could not be encoded. Check its effects before retrying."}).encode()
    if len(payload) > _REPLY_LIMIT:
        payload = json.dumps({"ok": False, "error": "daemon_reply_too_large: the command returned more than "
                              "8 MiB. Check its effects before retrying."}).encode()
    return payload + b"\n"


async def serve(base_dir=None):
    """Run the daemon: own a Pool, serve calls on the unix socket until shutdown. Refuses to start if another
    live daemon already owns this base_dir (logs the holder pid). The socket is 0600 in the runtime dir."""
    from hutch.pool import Pool

    lock = _Lock(lock_path(base_dir))
    holder = lock.acquire()
    if holder:
        log.error("a hutch daemon (pid %s) already owns this profile directory", holder)
        return
    try:
        path = socket_path(base_dir)
        with contextlib.suppress(FileNotFoundError):
            if not stat.S_ISSOCK(os.lstat(path).st_mode):
                raise FileExistsError("daemon socket path is occupied by a different file")
        pool = Pool(base_dir=base_dir)
        try:
            await pool.start()
            await _serve_pool(pool, path)
        finally:
            # start() shields driver discovery. Even a cancelled start can
            # leave a driver to stop before the next daemon can safely run.
            closing = asyncio.create_task(pool.stop(keep_windows=True))
            await drain(closing)
            closing.result()
    finally:
        lock.release()


async def _serve_pool(pool, path):
    activity = {}
    handlers = set()
    stopping = False

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            if stopping:
                return
            req, error = await _read_request(reader)
            if stopping or (req is None and not error):
                return
            if error:
                resp = {"ok": False, "error": error}
            else:
                try:
                    resp = await _dispatch(pool, req, activity)
                except Exception as exc:
                    resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            writer.write(_reply(resp))
            await asyncio.wait_for(writer.drain(), _FRAME_TIMEOUT)
            writer.close()
            await asyncio.wait_for(writer.wait_closed(), _FRAME_TIMEOUT)
        except (OSError, asyncio.TimeoutError):
            writer.transport.abort()
        finally:
            handlers.discard(task)
            if stopping:
                # close() can wait indefinitely for a stalled reader to
                # consume buffered output, blocking server.wait_closed().
                writer.transport.abort()
            else:
                writer.close()

    server = await asyncio.start_unix_server(handle, path=path, limit=_REQUEST_LIMIT, start_serving=False)
    original = None
    reaper = None

    async def shutdown():
        if reaper is not None:
            handlers.add(reaper)
        try:
            await cancel_and_drain(*handlers)
            await server.wait_closed()
        finally:
            if original is not None:
                _remove_owned(path, original)

    try:
        bound = os.lstat(path)
        if not stat.S_ISSOCK(bound.st_mode):
            raise OSError("daemon socket changed during startup")
        original = bound
        os.chmod(path, 0o600)
        await server.start_serving()
        reaper = asyncio.create_task(_reap_loop(pool, activity))
        log.info("hutch daemon ready")
        # The server is already accepting calls. Closing a listener
        # alone can leave wait_closed waiting on an idle connected client.
        await asyncio.Future()
    except asyncio.CancelledError:
        pass
    finally:
        stopping = True
        server.close()
        cleanup = asyncio.create_task(shutdown())
        await drain(cleanup)
        cleanup.result()


@dataclass
class _Activity:
    busy: int = 0
    opened: bool = False
    closing: bool = False
    idle_since: float = 0.0
    keepalive: float | None = None


async def _dispatch(pool, req, activity):
    op = req.get("op", "call")
    if op == "ping":
        return {"ok": True, "result": "pong"}
    if op not in ("call", "keepalive"):
        return {"ok": False, "error": f"unknown op '{op}'"}
    session = req["session"]
    state = activity.get(session)
    if state and state.closing:
        return {"ok": False, "error": "daemon_session_closing: command not started. "
                "Wait for idle cleanup, then check the session and target."}
    if op == "keepalive":
        try:
            seconds = float(req.get("seconds", IDLE_REAP))
            if not math.isfinite(seconds):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            return {"ok": False, "error": "daemon_keepalive_invalid: use a finite duration in seconds."}
        if state is None:
            state = activity[session] = _Activity(idle_since=time.monotonic())
        state.keepalive = min(seconds, KEEPALIVE_CAP)
        return {"ok": True, "result": state.keepalive}

    from hutch import commands
    commands.check_tab_selector(req["cmd"], req.get("kw") or {}, req.get("tab"))
    if state is None:
        state = activity[session] = _Activity()
    # Claim before the first await, including launch and tab selection.
    state.busy += 1
    try:
        pool.discover()  # pick up profiles created since the daemon started
        s = await pool.get(session, launch=True)
        state.opened = True
        if req.get("tab") is not None:
            from hutch.cli import _tab_target
            await s.use_tab(await _tab_target(s, req["tab"]))
        result = await commands.call(s, req["cmd"], req.get("kw") or {}, req.get("positional") or [])
        return {"ok": True, "result": result}
    finally:
        state.busy -= 1
        if not state.busy:
            if state.opened:
                state.idle_since = time.monotonic()
            elif state.keepalive is None:
                del activity[session]


def _reap_window(keepalive_secs):
    """How long a session may sit idle before it is reaped: a 15-min floor, raised by a hunt's keepalive up
    to a 2-h cap."""
    return min(max(keepalive_secs or IDLE_REAP, IDLE_REAP), KEEPALIVE_CAP)


async def _reap_loop(pool, activity):
    while True:
        await asyncio.sleep(_REAP_TICK)
        for session in list(activity):
            # A previous close may have yielded to newer calls on other sessions.
            state = activity.get(session)
            if state is None or state.busy:
                continue
            idle = time.monotonic() - state.idle_since
            if idle < _reap_window(state.keepalive):
                continue
            if state.opened:
                state.closing = True
                try:
                    await pool.close(session)
                except Exception as exc:
                    # Retry cleanup on the next tick. Don't dispatch onto a
                    # session whose shutdown may have partially completed.
                    log.warning("idle session close failed (%s), will retry", type(exc).__name__)
                    continue
                log.info("reaped idle session (idle %.0fs)", idle)
            del activity[session]
