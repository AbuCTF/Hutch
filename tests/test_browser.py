import errno
import http.server
import os
import re
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest
import pytest_asyncio

from hutch import browser
from hutch.pool import Pool
from hutch.session import Session, _ref


def test_ref_resolution():
    assert _ref("e12") == "aria-ref=e12"
    assert _ref("f1e3") == "aria-ref=f1e3"
    assert _ref("#e12") == "#e12"
    assert _ref("button") == "button"


def test_build_args():
    args = browser.build_args("/p", headless=True, proxy="http://127.0.0.1:8080")
    port = [a for a in args if a.startswith("--remote-debugging-port=")]
    assert len(port) == 1 and port[0] != "--remote-debugging-port=0"
    assert browser.build_args("/p", port=4567).count("--remote-debugging-port=4567") == 1
    assert not any("AutomationControlled" in a or a in ("--test-type", "--enable-automation") for a in args)
    assert "--headless=new" in args and "--ignore-certificate-errors" not in args
    assert not any("site-per-process" in a for a in args)
    plain = browser.build_args("/p", debug=False)
    assert not any(a.startswith("--remote-debugging") for a in plain)


def test_clone_skips_caches_and_locks(tmp_path):
    src = tmp_path / "src"
    (src / "Default" / "Cache").mkdir(parents=True)
    (src / "Default" / "Cookies").write_text("c")
    (src / "Default" / "Cache" / "blob").write_text("x")
    (src / "DevToolsActivePort").write_text("1\n/x")
    browser.clone_profile(str(src), str(tmp_path / "dst"))
    assert (tmp_path / "dst" / "Default" / "Cookies").exists()
    assert not (tmp_path / "dst" / "Default" / "Cache").exists()
    assert not (tmp_path / "dst" / "DevToolsActivePort").exists()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("www")
    (root / "index.html").write_text("<title>t</title><button>go</button>")
    handler = lambda *a, **kw: http.server.SimpleHTTPRequestHandler(*a, directory=str(root), **kw)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest_asyncio.fixture
async def base(tmp_path):
    yield str(tmp_path / "profiles")
    for name in os.listdir(tmp_path / "profiles") if (tmp_path / "profiles").exists() else []:
        await browser.stop(str(tmp_path / "profiles" / name))


@pytest.mark.asyncio
async def test_native_session_is_real_browser(base, site):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("real", headless=True)
        assert s.status()["launcher"] == "native" and s._owned
        state = await s.goto(site)
        assert "[ref=" in state["dom"]
        assert await s.evaluate("navigator.webdriver") is False
        assert "Headless" not in await s.evaluate("navigator.userAgent")
        ref = re.search(r'button "go" \[ref=(\w+)\]', state["dom"]).group(1)
        await s.click(ref)
    assert browser.status(os.path.join(base, "real")) is None


@pytest.mark.skipif(os.name != "posix", reason="only there does a program that ended wait for its starter")
def test_a_browser_that_ended_is_gone_from_the_process_table(tmp_path):
    pid = browser.spawn(str(tmp_path / "ended"), headless=True)["pid"]
    os.kill(pid, signal.SIGKILL)
    end = time.monotonic() + 5
    with pytest.raises(ProcessLookupError):
        while time.monotonic() < end:
            os.kill(pid, 0)
            time.sleep(0.02)


@pytest.mark.asyncio
async def test_second_client_attaches_without_owning(base, site):
    async with Pool(base_dir=base) as owner:
        s = await owner.create("shared", headless=True)
        await s.goto(site + "/?owner")
        async with Pool(base_dir=base) as agent:
            other = await agent.get("shared", launch=True)
            assert not other._owned
            assert any("owner" in p["url"] for p in await other.pages())
        assert browser.status(os.path.join(base, "shared"))
        assert s.is_alive


@pytest.mark.asyncio
async def test_relaunch_restores_tabs_and_session_state(base, site):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("restore", headless=True, restore=True)
        await s.goto(site + "/?a")
        await s.evaluate("sessionStorage.setItem('k', 'v'); document.cookie = 'sid=1; path=/'")
        await s.close()
        s = await pool.get("restore", launch=True)
        page = next(p for p in s._pages if p.url.endswith("?a"))
        assert await page.evaluate("sessionStorage.getItem('k')") == "v"
        assert "sid=1" in await page.evaluate("document.cookie")


@pytest.mark.asyncio
async def test_relaunch_opens_no_old_tab_unless_asked(base, site):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("fresh", headless=True)
        await s.goto(site + "/?left-open")
        await s.evaluate("document.cookie = 'sid=1; path=/'")
        await s.close()
        s = await pool.get("fresh", launch=True)
        assert not [p for p in s._context.pages if "left-open" in p.url]
        assert "sid" in [c["name"] for c in await s._context.cookies(site)]


@pytest.mark.asyncio
async def test_browser_exit_hibernates_session(base, site):
    async with Pool(base_dir=base) as pool:
        s = await pool.create("gone", headless=True)
        await s.goto(site)
        gone = []
        s.on_close(gone.append)
        stream = await s.observations()
        await browser.stop(s.profile_dir)
        for _ in range(50):
            if gone:
                break
            await __import__("asyncio").sleep(0.05)
        assert gone == ["gone"] and not s.is_alive
        assert (await s.observations()).terminal == "disconnected"
        s = await pool.get("gone", launch=True)
        assert (await s.observations()).stream_id != stream.stream_id
        assert s.is_alive


@pytest.mark.asyncio
async def test_joining_client_acts_on_the_tab_in_front(base, site):
    async with Pool(base_dir=base) as owner:
        s = await owner.create("front", headless=True, driver="playwright")
        await s.goto(site + "/?a")
        st = browser.status(s.profile_dir)
        for q in ("b", "c"):
            await browser.cdp_call(st["ws"], "Target.createTarget", {"url": f"{site}/?{q}"})
        targets = (await browser.cdp_call(st["ws"], "Target.getTargets"))["targetInfos"]
        b = next(t["targetId"] for t in targets if t["url"].endswith("?b"))
        await browser.cdp_call(st["ws"], "Target.activateTarget", {"targetId": b})
        async with Pool(base_dir=base) as agent:
            other = await agent.get("front", launch=True)
            assert other._active_page().url.endswith("?b")


def test_chrome_is_the_default_browser(tmp_path):
    assert browser.DEFAULT_BROWSER == "chrome"
    assert Session("d", str(tmp_path / "default")).browser == "chrome"


def test_chrome_never_resolves_to_a_test_build(tmp_path, monkeypatch):
    fake = tmp_path / "ms-playwright" / "chrome"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("HUTCH_CHROME", str(fake))
    monkeypatch.setitem(browser._CANDIDATES["chrome"], sys.platform, [])
    with pytest.raises(browser.BrowserError, match="not stock Google Chrome"):
        browser.find_executable("chrome")


def test_the_everyday_profile_is_never_launched(tmp_path, monkeypatch):
    for home in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(home, str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    main = tmp_path / {"win32": "Local/Google/Chrome/User Data", "darwin": "Library/Application Support/Google/Chrome"}.get(
        sys.platform, ".config/google-chrome")
    assert browser.main_profile(main) == "chrome"
    assert browser.main_profile(main / "Default") == "chrome"
    assert browser.main_profile(tmp_path / ".hutch" / "profiles" / "x") is None
    with pytest.raises(browser.BrowserError, match="everyday chrome profile"):
        browser.spawn(str(main), headless=True)


def test_a_fixed_port_is_published_for_the_files_readers(tmp_path):
    import http.server
    import json as _json
    import threading

    class Version(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = _json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.server.server_port}/devtools/browser/abc"})
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Version)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_port
        assert browser.publish_endpoint(str(tmp_path), 1) is None
        assert browser.publish_endpoint(str(tmp_path), port) == (port, f"ws://127.0.0.1:{port}/devtools/browser/abc")
        assert browser.read_endpoint(str(tmp_path)) == (port, f"ws://127.0.0.1:{port}/devtools/browser/abc")
    finally:
        server.shutdown()
        server.server_close()


def test_forget_tabs_empties_sessions_but_keeps_cookies_storage_and_logins(tmp_path):
    cleared = ["Default/Sessions/Tabs_1", "Default/Sessions_Encrypted/Tabs_2",
               "Profile 1/Sessions_Encrypted/Session_3", "Default/Current Session", "Default/Last Tabs"]
    kept = ["Default/Session Storage/000003.log", "Default/Cookies", "Default/Login Data",
            "Default/Local Storage/leveldb/000005.log"]  # a warm profile lives on these -- never touched
    for name in cleared + kept:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")
    browser.forget_tabs(str(tmp_path))
    assert not [n for n in cleared if (tmp_path / n).exists()]       # every tab/session file gone
    assert all((tmp_path / n).exists() for n in kept)               # cookies, storage and logins survive


def test_extra_chrome_args_are_checked():
    flags = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]
    assert browser.check_extra_args(flags) == flags
    assert browser.check_extra_args(None) == []
    for bad in ("use-angle=swiftshader", "--proxy-server=http://x:1", "--user-data-dir=/tmp/x",
                "--remote-debugging-port=9", "--host-resolver-rules=MAP * 1.2.3.4"):
        with pytest.raises(ValueError):
            browser.check_extra_args([bad])
    assert browser.build_args("/p", url="about:blank", extra=flags)[-4:-1] == flags


def _attempt_launch(root, log, *, pipe=False):
    return browser._launch(str(root), ["unused"], {}, log, headless=True, debug=True,
                           browser=None, executable="unused", tie_to_parent=False,
                           timeout=0, kw={}, pipe=pipe)


@pytest.mark.parametrize("failure", ["permission", "missing", "disk"])
def test_failed_pipe_launch_releases_handles(tmp_path, monkeypatch, failure):
    closed = Mock(wraps=os.close)
    launch_os = Mock(wraps=os, close=closed)
    launch_os.name = os.name
    monkeypatch.setattr(browser, "os", launch_os)
    proc = Mock(pid=123, poll=Mock(return_value=None))
    error = {"permission": PermissionError, "missing": FileNotFoundError, "disk": OSError}[failure]
    start = Mock(return_value=proc, side_effect=None if failure == "disk" else error())
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(browser.threading, "Thread", Mock())
    if failure == "disk":
        monkeypatch.setattr(browser.json, "dump", Mock(side_effect=OSError(errno.ENOSPC, "no space")))
    previous = tmp_path / "hutch_browser.json"
    previous.write_text('{"browser":"prior"}')
    log = (tmp_path / "launch.log").open("wb")
    with pytest.raises(error):
        _attempt_launch(tmp_path, log, pipe=True)
    assert browser.read_state(tmp_path) == {"browser": "prior"}
    assert set(tmp_path.iterdir()) == {previous, tmp_path / "launch.log"}
    assert log.closed and closed.call_count == 4
    assert len({call.args[0] for call in closed.call_args_list}) == 4
    if failure == "disk":
        proc.terminate.assert_called_once()
        proc.wait.assert_called()
    else:
        assert start.call_count == (2 if failure == "permission" and sys.platform == "win32" else 1)


def test_timeout_reaps_unresponsive_child(tmp_path, monkeypatch):
    proc = Mock(pid=123, poll=Mock(return_value=None))
    proc.wait.side_effect = [subprocess.TimeoutExpired("local", 1), -9]
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
    monkeypatch.setattr(browser.threading, "Thread", Mock())
    with pytest.raises(browser.BrowserError, match="debugging port"):
        _attempt_launch(tmp_path, (tmp_path / "launch.log").open("wb"))
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert len(proc.wait.call_args_list) == 2
    assert all(0 < call.kwargs["timeout"] <= 5 for call in proc.wait.call_args_list)


def test_partial_pipe_allocation_is_released(tmp_path, monkeypatch):
    import socket

    module, name = (os, "pipe") if sys.platform == "win32" else (socket, "socketpair")
    allocate = getattr(module, name)
    handles = []

    def once():
        if handles:
            raise OSError(errno.EMFILE, "out of handles")
        pair = allocate()
        handles.extend(pair if module is os else [s.fileno() for s in pair])
        return pair

    monkeypatch.setattr(module, name, once)
    with pytest.raises(OSError, match="out of handles"):
        _attempt_launch(tmp_path, (tmp_path / "launch.log").open("wb"), pipe=True)
    for fd in handles:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_interrupted_metadata_is_never_copied(tmp_path):
    import tarfile

    src = tmp_path / "generated"
    src.mkdir()
    (src / ".hutch-write-abcd.tmp").write_text("partial")
    (src / "keep.tmp").write_text("other")
    browser.clone_profile(str(src), str(tmp_path / "clone"))
    assert [p.name for p in (tmp_path / "clone").iterdir()] == ["keep.tmp"]
    archive = tmp_path / "local.tar.gz"
    browser.export_profile(str(src), str(archive))
    with tarfile.open(archive) as tar:
        assert set(tar.getnames()) == {"hutch-profile", "hutch-profile/keep.tmp"}
