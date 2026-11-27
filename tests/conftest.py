"""Test browsers never outlive the run: any Chrome on a test profile is killed with its whole group.

Adapted from the CDP-test reaper in 6276dc9 so every test that launches Chrome is covered.
"""

import contextlib
import os
import signal
import sys
import tempfile
import time

import pytest

_PREFIXES = tuple(os.fsencode(f"--user-data-dir={root}") for root in (
    os.path.expanduser("~/.hutch/test-"),
    os.path.join(tempfile.gettempdir(), "hutch-test-"),
    os.path.join(tempfile.gettempdir(), f"pytest-of-{os.environ.get('USER', '')}"),
))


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
            if not any(arg.startswith(_PREFIXES) for arg in argv):
                continue
            pgid = os.getpgid(pid)
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if pgid != os.getpgrp():
            found[pid] = pgid
    return found


def reap():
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


@pytest.fixture(scope="session", autouse=True)
def no_stray_browsers():
    reap()
    yield
    survivors = reap()
    if survivors:
        pytest.fail(f"test browsers survived cleanup: {sorted(survivors)}")
