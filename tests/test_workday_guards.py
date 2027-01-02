"""Only the disposable child created for the workload can be interrupted."""

import os
from concurrent.futures import Future
from types import SimpleNamespace

import bench_workday as bench
import pytest


def _session(tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    return SimpleNamespace(_pid=os.getpid() + 1, _child_exit=Future(), endpoint=None, private=True,
                           headless=True, _owned=True, profile_dir=profile)


@pytest.mark.parametrize("change", [
    {"_owned": False}, {"private": False}, {"headless": False}, {"endpoint": "external"},
    {"_pid": None}, {"_pid": 0}, {"_pid": 1}, {"_pid": os.getpid()}, {"_child_exit": None},
    {"_child_exit": "exited"}, {"profile_dir": "root"}, {"profile_dir": "outside"},
])
def test_reject_before_opening_a_handle(tmp_path, monkeypatch, change):
    session = _session(tmp_path)
    if change.get("_child_exit") == "exited":
        session._child_exit.set_result(True)
    elif "profile_dir" in change:
        session.profile_dir = tmp_path if change["profile_dir"] == "root" else tmp_path.parent
    else:
        vars(session).update(change)
    monkeypatch.setattr(os, "pidfd_open", lambda *_: pytest.fail("opened a pidfd"), raising=False)
    with pytest.raises(RuntimeError, match="owned"):
        bench._interrupt_child(session, tmp_path)


@pytest.mark.parametrize("state", ["foreign", "finished", "vanished", "child"])
def test_check_parent_and_exit_again_after_opening(tmp_path, monkeypatch, state):
    session = _session(tmp_path)
    closed, sent = [], []
    handle = object()
    kill = object()

    def parent(pid):
        assert pid == session._pid
        if state == "finished":
            session._child_exit.set_result(True)
        if state == "vanished":
            raise ProcessLookupError
        return 0 if state == "foreign" else os.getpid()

    monkeypatch.setattr(bench, "_parent_pid", parent)
    monkeypatch.setattr(bench, "os", SimpleNamespace(pidfd_open=lambda pid: handle,
                                                   getpid=os.getpid, close=closed.append))
    monkeypatch.setattr(bench, "signal", SimpleNamespace(SIGKILL=kill,
                                                       pidfd_send_signal=lambda *args: sent.append(args)))
    if state == "child":
        bench._interrupt_child(session, tmp_path)
    else:
        with pytest.raises((RuntimeError, ProcessLookupError)):
            bench._interrupt_child(session, tmp_path)
    assert closed == [handle]
    assert sent == ([(handle, kill)] if state == "child" else [])
