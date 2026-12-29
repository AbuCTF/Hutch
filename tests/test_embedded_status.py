"""An offline Python scheduler and a command-line inventory client."""

import json
import subprocess
import sys

import pytest

from hutch import __version__, browser, doctor


def test_scheduler_accepts_only_an_exact_build_and_protocol():
    status = doctor.embedded_status(browser=sys.executable, required_version=__version__, protocol=1)
    assert status["protocol"] == {"min": 1, "max": 1, "selected": 1}
    assert status["state"] == "unprobed"
    assert status["mode"] == "local" and status["supportedMode"]
    assert status["runtimeLocation"] in ("native", "wsl")
    assert status["browserLocation"] == status["runtimeLocation"]
    assert status["platform"] == sys.platform
    assert status["prerequisites"] and not status["blockers"]


@pytest.mark.parametrize("kwargs,code", [
    ({"required_version": "0.0.1"}, "VERSION_MISMATCH"),
    ({"required_version": "latest"}, "VERSION_MISMATCH"),
    ({"protocol": 0}, "PROTOCOL_MISMATCH"),
    ({"protocol": True}, "PROTOCOL_MISMATCH"),
    ({"mode": "windows-bridge"}, "UNSUPPORTED_MODE"),
])
def test_incompatibility_precedes_discovery(monkeypatch, kwargs, code):
    monkeypatch.setattr(browser, "find_executable", lambda *_: pytest.fail("unexpected discovery"))
    status = doctor.embedded_status(**kwargs)
    assert status["code"] == code and status["blockers"] == [code]
    assert status["state"] == "blocked"


def test_inventory_cli(tmp_path):
    missing = str(tmp_path / "private-browser")
    result = subprocess.run([sys.executable, "-m", "hutch.cli", "doctor", "--embedded", "--json",
                             "--browser", missing, "--protocol", "1", "--require-version", __version__],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and not result.stderr
    assert json.loads(result.stdout) == doctor.embedded_status(browser=missing)
    assert missing not in result.stdout


@pytest.mark.skipif(sys.platform != "linux", reason="Linux path simulation")
def test_browser_on_other_side(monkeypatch):
    monkeypatch.setattr(browser, "is_wsl", lambda: True)
    result = doctor.embedded_status(browser=r"C:\Apps\chrome.exe")
    assert result["runtimeLocation"] == "wsl" and result["browserLocation"] == "windows"
    assert result["code"] == "BROWSER_OTHER_SIDE" and not result["supportedMode"]
    assert "Apps" not in json.dumps(result)


def test_unknown_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "unknown")
    assert doctor.embedded_status()["code"] == "UNSUPPORTED_PLATFORM"


def test_unreadable_metadata_leaves_no_path(monkeypatch, tmp_path):
    from importlib import metadata

    def unreadable(_):
        raise OSError(str(tmp_path))

    monkeypatch.setattr(metadata, "version", unreadable)
    result = doctor.embedded_status()
    assert result["code"] == "DRIVER_UNREADABLE"
    assert str(tmp_path) not in json.dumps(result)


def test_inventory_cli_success():
    result = subprocess.run([sys.executable, "-m", "hutch", "doctor", "--embedded",
                             "--browser", sys.executable], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == doctor.embedded_status(browser=sys.executable)
