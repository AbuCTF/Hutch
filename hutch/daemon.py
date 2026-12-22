"""An opt-in session daemon: one long-lived process owns a Pool and serves ``hutch call`` over a unix
socket, so a Session's in-process state (secret masks, mouse position, element refs, scope blocks) persists
across calls instead of being rebuilt per process.

Off by default. ``HUTCH_DAEMON=1`` routes ``hutch call`` through the daemon (auto-starting it); ``HUTCH_NO_DAEMON=1``
is the hard off. Any daemon failure falls back to the per-process path and is logged. The daemon runs as the
operator, the same uid as ``hutch call`` today, and changes no scope or egress: every forwarded call runs the
same ``commands.call``, so redaction, the scope gate and every guard are identical. One live daemon owns a
base_dir (a lock names the holder on refusal); a session idle past the reap window is dropped unless a hunt set
a keepalive. Reaping drops the in-process Session only -- the warm browser and its cookies stay.
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import time

log = logging.getLogger("hutch.daemon")

IDLE_REAP = 900.0          # drop a Session 15 min after its last call
KEEPALIVE_CAP = 7200.0     # a hunt may hold a Session warm for at most 2 h
_REAP_TICK = 30.0          # how often the reaper scans
_CONNECT_TIMEOUT = 5.0
_START_TIMEOUT = 8.0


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
    """Forward one call to the daemon. Returns ``("ok", result)``; ``("error", message)`` for a command that
    ran and raised (surface it, do not re-run); or ``("fallback", None)`` when the daemon is unreachable, so
    the caller runs the per-process path. A fallback is always logged."""
    path = socket_path(base_dir)
    try:
        reader, writer = await _dial(path, base_dir, autostart=autostart)
    except Exception as exc:
        log.warning("hutch daemon unreachable (%s); running this call in-process", exc)
        return "fallback", None
    try:
        req = {"op": "call", "session": session, "cmd": cmd, "kw": kw or {},
               "positional": list(positional or ()), "tab": tab}
        writer.write((json.dumps(req) + "\n").encode())
        await writer.drain()
        line = await reader.readline()
        if not line:
            raise ConnectionError("daemon closed the connection")
        resp = json.loads(line)
    except Exception as exc:
        log.warning("hutch daemon call failed (%s); running this call in-process", exc)
        return "fallback", None
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
    return ("ok", resp.get("result")) if resp.get("ok") else ("error", resp.get("error") or "daemon call failed")


async def _dial(path, base_dir, *, autostart):
    try:
        return await asyncio.wait_for(asyncio.open_unix_connection(path), _CONNECT_TIMEOUT)
    except (FileNotFoundError, ConnectionRefusedError):
        if not autostart:
            raise
    _spawn_daemon(base_dir)
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            return await asyncio.wait_for(asyncio.open_unix_connection(path), _CONNECT_TIMEOUT)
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

class _Lock:
    """One live daemon owns a base_dir. ``acquire`` returns the holder's pid if another live daemon has it."""

    def __init__(self, path):
        self.path = path
        self._fd = None

    def acquire(self):
        import fcntl
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            with contextlib.suppress(OSError):
                held = os.read(self._fd, 32).decode().strip()
            os.close(self._fd)
            self._fd = None
            return held or "another daemon"
        os.ftruncate(self._fd, 0)
        os.write(self._fd, str(os.getpid()).encode())
        os.fsync(self._fd)
        return None

    def release(self):
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None
        with contextlib.suppress(OSError):
            os.remove(self.path)


async def serve(base_dir=None):
    """Run the daemon: own a Pool, serve calls on the unix socket until shutdown. Refuses to start if another
    live daemon already owns this base_dir (logs the holder pid). The socket is 0600 in the runtime dir."""
    from hutch.pool import Pool

    lock = _Lock(lock_path(base_dir))
    holder = lock.acquire()
    if holder:
        log.error("a hutch daemon (pid %s) already owns base_dir %s", holder, base_dir or ".")
        return
    path = socket_path(base_dir)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    pool = Pool(base_dir=base_dir)
    await pool.start()
    last_call = {}      # session -> monotonic time of its last call
    keepalive = {}      # session -> seconds this session may stay idle (<= KEEPALIVE_CAP)

    async def handle(reader, writer):
        try:
            line = await reader.readline()
            if not line:
                return
            req = json.loads(line)
            resp = await _dispatch(pool, req, last_call, keepalive)
        except Exception as exc:  # never let one bad request kill the daemon
            resp = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        with contextlib.suppress(Exception):
            writer.write((json.dumps(resp, default=str) + "\n").encode())
            await writer.drain()
        with contextlib.suppress(Exception):
            writer.close()

    server = await asyncio.start_unix_server(handle, path=path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    reaper = asyncio.ensure_future(_reap_loop(pool, last_call, keepalive))
    log.info("hutch daemon up on %s (base_dir %s)", path, base_dir or ".")
    try:
        await server.serve_forever()
    except asyncio.CancelledError:
        pass  # a stop signal (SIGTERM, or a cancelled task) -- fall through and clean up
    finally:
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()
        reaper.cancel()
        with contextlib.suppress(Exception):
            await pool.stop(keep_windows=True)   # leave the warm browsers running
        lock.release()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


async def _dispatch(pool, req, last_call, keepalive):
    op = req.get("op", "call")
    if op == "ping":
        return {"ok": True, "result": "pong"}
    if op == "keepalive":
        session = req["session"]
        keepalive[session] = min(float(req.get("seconds", IDLE_REAP)), KEEPALIVE_CAP)
        return {"ok": True, "result": keepalive[session]}
    if op != "call":
        return {"ok": False, "error": f"unknown op '{op}'"}
    from hutch import commands
    session = req["session"]
    pool.discover()  # pick up a profile created since the daemon started (skips known ones)
    s = await pool.get(session, launch=True)
    if req.get("tab") is not None:
        from hutch.cli import _tab_target
        await s.use_tab(await _tab_target(s, req["tab"]))
    result = await commands.call(s, req["cmd"], req.get("kw") or {}, req.get("positional") or [])
    last_call[session] = time.monotonic()
    return {"ok": True, "result": result}


def _reap_window(keepalive_secs):
    """How long a session may sit idle before it is reaped: a 15-min floor, raised by a hunt's keepalive up
    to a 2-h cap."""
    return min(max(keepalive_secs or IDLE_REAP, IDLE_REAP), KEEPALIVE_CAP)


async def _reap_loop(pool, last_call, keepalive):
    while True:
        await asyncio.sleep(_REAP_TICK)
        now = time.monotonic()
        for session, seen in list(last_call.items()):
            window = _reap_window(keepalive.get(session))
            if now - seen >= window:
                last_call.pop(session, None)
                keepalive.pop(session, None)
                with contextlib.suppress(Exception):
                    await pool.close(session)   # drop the in-process Session; the warm browser stays
                log.info("reaped idle session '%s' (idle %.0fs)", session, now - seen)
