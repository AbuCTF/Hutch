import asyncio
import contextlib
import functools
import http.server
import json
import os
import threading

import pytest
import pytest_asyncio

from hutch import daemon
from hutch.pool import Pool

_FIX = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest_asyncio.fixture
async def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=_FIX)
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}/"
    srv.shutdown()


def test_models_command_runs_and_degrades_without_the_extra():
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "hutch", "models", "status"], cwd=root,
                       env={**os.environ, "PYTHONPATH": root}, capture_output=True, text=True, timeout=30)
    out = r.stdout + r.stderr
    assert "Traceback" not in out  # never crashes
    assert any(s in out for s in ("vision extra", "ready", "not downloaded"))  # extra present -> status, else install hint


def test_enabled_respects_the_opt_in_env(monkeypatch):
    monkeypatch.delenv("HUTCH_DAEMON", raising=False)
    monkeypatch.delenv("HUTCH_NO_DAEMON", raising=False)
    assert daemon.enabled() is False                 # off by default
    monkeypatch.setenv("HUTCH_DAEMON", "1")
    assert daemon.enabled() is True                  # opt-in
    monkeypatch.setenv("HUTCH_NO_DAEMON", "1")
    assert daemon.enabled() is False                 # hard off wins


@pytest.mark.asyncio
async def test_call_falls_back_and_logs_when_the_daemon_is_unreachable(tmp_path, caplog):
    with caplog.at_level("WARNING", logger="hutch.daemon"):
        verdict, value = await daemon.call(str(tmp_path), "nope", "page_state", {}, [], autostart=False)
    assert verdict == "fallback" and value is None   # caller runs the per-process path
    assert any("in-process" in r.message for r in caplog.records)  # and it is logged


def test_lock_refuses_a_second_daemon_and_names_the_holder(tmp_path):
    path = str(tmp_path / "d.lock")
    first = daemon._Lock(path)
    assert first.acquire() is None                   # the first daemon owns it
    second = daemon._Lock(path)
    assert second.acquire() == str(os.getpid())      # the second is refused, told who holds it
    first.release()
    assert daemon._Lock(path).acquire() is None       # released -> free again


def test_reap_window_floors_at_15min_and_caps_keepalive_at_2h():
    assert daemon._reap_window(None) == daemon.IDLE_REAP          # default is the 15-min floor
    assert daemon._reap_window(60) == daemon.IDLE_REAP            # a keepalive under the floor -> floor
    assert daemon._reap_window(3600) == 3600                      # a hunt's keepalive raises the window
    assert daemon._reap_window(99999) == daemon.KEEPALIVE_CAP     # capped at 2 h


@pytest.mark.asyncio
async def test_daemon_forwards_calls_holds_one_session_and_masks_a_secret(tmp_path, site):
    from hutch import secrets as _secrets
    base = str(tmp_path / "profiles")
    os.makedirs(base, exist_ok=True)
    _secrets.set_secret("tok", "SECRETVAL123", ["localhost"])
    setup = Pool(base_dir=base)                       # write the profile without launching; the daemon discovers it
    await setup.start()
    await setup.create("d1", headless=True, launch=False)
    await setup.stop()

    task = asyncio.ensure_future(daemon.serve(base_dir=base))
    try:
        path = daemon.socket_path(base)
        for _ in range(100):
            if os.path.exists(path):
                break
            await asyncio.sleep(0.1)
        assert os.path.exists(path)
        assert oct(os.stat(path).st_mode)[-3:] == "600"            # socket is operator-only

        async def call(cmd, *positional):
            return await daemon.call(base, "d1", cmd, {}, list(positional), autostart=False)

        assert (await call("goto", site + "native_input.html"))[0] == "ok"   # call 1: launch + navigate
        assert (await call("fill", "#f", "{{tok}}"))[0] == "ok"              # call 2: fill the secret (same session)
        verdict, value = await call("evaluate", "document.getElementById('f').value")  # call 3: read it back
        assert verdict == "ok"
        assert "SECRETVAL123" not in json.dumps(value)                       # masked through the daemon
        bad = await call("no_such_command_xyz")
        assert bad[0] == "error"                                            # a command error is surfaced, not a fallback
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
