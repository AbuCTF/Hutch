"""A CLI browser can outlive its launching subprocess while its test still runs."""

import os
import sys
from unittest.mock import patch

import conftest
import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process cleanup")
@pytest.mark.parametrize("owner", ["other", "current", "dead", "missing", "malformed", "symlink"])
def test_orphan_cleanup_obeys_live_pytest_owner(tmp_path, owner):
    root = tmp_path / "pytest-of-worker" / "pytest-123"
    root.mkdir(parents=True)
    if owner == "symlink":
        (root / "fake").write_text(str(os.getppid()))
        (root / ".lock").symlink_to("fake")
    elif owner != "missing":
        pid = {"other": os.getppid(), "current": os.getpid(), "dead": 999999999}.get(owner, "invalid")
        (root / ".lock").write_text(str(pid))
    profile = os.fsencode(f"--user-data-dir={root}/test_cli0/profiles/c")
    argv = b"chrome\0" + profile + b"\0"
    original = open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/999999999/cmdline":
            from io import BytesIO
            return BytesIO(argv)
        return original(path, *args, **kwargs)

    with patch.object(os, "listdir", return_value=["999999999"]), \
            patch.object(os, "getpgid", return_value=999999999), \
            patch.object(conftest, "_ours_or_orphaned", return_value=True), \
            patch.object(conftest, "_TEMP_ROOT", os.fsencode(tmp_path)), \
            patch.object(conftest, "_PREFIXES", (os.fsencode(f"--user-data-dir={tmp_path}/pytest-of-"),)), \
            patch("builtins.open", fake_open):
        found = conftest._browsers()
    assert found == ({} if owner == "other" else {999999999: 999999999})
