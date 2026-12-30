"""Test browsers never outlive the run: a Chrome on a test profile that this run started, or that lost its
starter, is killed with its whole group. Browsers owned by another live test run are left alone.

Nor do their profiles: each test's temp files live in a folder of their own, removed when the test ends, under
one folder for the run, removed once its browsers are gone. /tmp is often memory, and profiles are big.

Adapted from the CDP-test reaper in 6276dc9 so every test that launches Chrome is covered.
"""

import contextlib
import os
import re
import shutil
import signal
import sys
import tempfile
import time

import pytest
import pytest_asyncio

_TEMP_ROOT = os.fsencode(tempfile.gettempdir())
_PREFIXES = tuple(os.fsencode(f"--user-data-dir={root}") for root in (
    os.path.expanduser("~/.hutch/test-"),
    os.path.join(tempfile.gettempdir(), "hutch-test-"),
    os.path.join(tempfile.gettempdir(), f"pytest-of-{os.environ.get('USER', '')}"),
))


def _ours_or_orphaned(pid):
    """A browser this run started, or one whose starter is gone; never another live run's."""
    with open(f"/proc/{pid}/stat") as f:
        ppid = int(f.read().rsplit(")", 1)[1].split()[1])
    if ppid in (1, os.getpid()):
        return True
    try:
        with open(f"/proc/{ppid}/comm") as f:
            return f.read().strip() == "systemd"
    except OSError:
        return True


def _other_pytest_run(profile):
    """Detached CLI browsers lose their parent. Check the owning pytest run's PID lock."""
    path = profile.partition(b"=")[2]
    match = re.match(re.escape(_TEMP_ROOT) + rb"/(pytest-of-[^/]+)/(pytest-[0-9]+)/", path)
    if not match:
        return False
    parent = os.path.join(_TEMP_ROOT, match[1])
    root = os.path.join(parent, match[2])
    if os.path.islink(parent) or os.path.islink(root):
        return False
    try:
        fd = os.open(root + b"/.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as lock:
            pid = int(lock.read(32))
    except (OSError, ValueError):
        return False
    return pid > 0 and pid != os.getpid() and os.path.isdir(f"/proc/{pid}")


def _browsers():
    if not sys.platform.startswith("linux"):
        return {}
    found = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().split(b"\0")
            profile = next((arg for arg in argv if arg.startswith(_PREFIXES)), None)
            if not profile or any(a.startswith(b"--type=") for a in argv):
                continue
            if not _ours_or_orphaned(pid) or _other_pytest_run(profile):
                continue
            pgid = os.getpgid(pid)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if pgid != os.getpgrp():
            found[pid] = pgid
    return found


def reap():
    if not sys.platform.startswith("linux"):
        return {}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        groups = set(_browsers().values())
        if not groups:
            return {}
        for pgid in groups:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, sig)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and _browsers():
            time.sleep(0.05)
    return _browsers()


def pytest_configure(config):
    """HUTCH_TEST_WINDOWS=1 gives every browser a window, on a screen or under xvfb-run, as a person has it."""
    config.addinivalue_line("markers", "windowless: about a browser that has no window")
    if os.environ.get("HUTCH_TEST_WINDOWS"):
        from hutch.session import Session
        start = Session.__init__
        Session.__init__ = lambda self, *args, **kw: start(self, *args, **{**kw, "headless": False})


def pytest_collection_modifyitems(items):
    if os.environ.get("HUTCH_TEST_WINDOWS"):
        for item in items:
            if item.get_closest_marker("windowless"):
                item.add_marker(pytest.mark.skip(reason="about a browser that has no window"))


@pytest.fixture(scope="session")
def run_tmp(tmp_path_factory):
    tmp_path_factory.getbasetemp()
    root = tempfile.mkdtemp(prefix="hutch-test-run-")
    yield root
    shutil.rmtree(root, ignore_errors=True)


@pytest_asyncio.fixture
async def local_document():
    """A real document origin with no subresource requests."""
    from aiohttp import web

    async def document(request):
        return web.Response(text='<title>Local document</title><link rel="icon" href="data:,"><h1>Ready</h1>',
                            content_type="text/html")

    app = web.Application()
    app.router.add_get("/document", document)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}/document"
    finally:
        await runner.cleanup()


@pytest.fixture(autouse=True)
def test_tmp(run_tmp):
    tempfile.tempdir = tempfile.mkdtemp(dir=run_tmp)
    yield
    here, tempfile.tempdir = tempfile.tempdir, None
    shutil.rmtree(here, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def no_stray_browsers(run_tmp):
    reap()
    yield
    survivors = reap()
    if survivors:
        pytest.fail(f"test browsers survived cleanup: {sorted(survivors)}")
