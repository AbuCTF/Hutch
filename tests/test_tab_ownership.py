"""Agents may notice the same free tab before either publishes a claim."""

import json
import os
from unittest.mock import Mock

import pytest

from hutch import Session, browser


def _candidate(root, name):
    session = Session(name, str(root), headless=True, capture=False)
    page = Mock(is_closed=Mock(return_value=False))
    session._pages = [page]
    session._target_ids[page] = "tab"
    session._mine.add(page)
    return session, page


def _stale(root):
    folder = root / "hutch_leases"
    folder.mkdir()
    path = folder / "tab"
    path.write_text(json.dumps({"owner": "gone", "session": "old", "pid": 2**22 + 12345}))
    return path


@pytest.mark.parametrize("stale", [False, True])
def test_delayed_claim_cannot_overwrite_the_winner(tmp_path, stale, monkeypatch):
    if stale:
        _stale(tmp_path)
    first, a = _candidate(tmp_path, "first")
    second, b = _candidate(tmp_path, "second")
    original = first._holder

    def inspect(tid):
        monkeypatch.setattr(first, "_holder", original)
        free = original(tid)
        assert free is None and second._lease(b)
        return free

    monkeypatch.setattr(first, "_holder", inspect)
    assert not first._lease(a)
    assert not first._leased and second._holder("tab") == "me"
    first._release_all()
    assert second._holder("tab") == "me"
    second._release_all()
    assert first._lease(a) and not second._lease(b)
    first._release_all()
    assert not list((tmp_path / "hutch_leases").iterdir())


def test_busy_record_is_not_reclaimed_or_removed(tmp_path, monkeypatch):
    session, page = _candidate(tmp_path, "candidate")
    path = _stale(tmp_path)
    original = path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(browser, "_lock", lambda _: False)
        assert not session._lease(page)
    assert not session._leased and path.read_bytes() == original
    assert session._lease(page) and session._holder("tab") == "me"
    session._release_all()
    assert not path.exists()


def test_replaced_record_cannot_grant_ownership(tmp_path, monkeypatch):
    session, page = _candidate(tmp_path, "candidate")
    path = _stale(tmp_path)
    original = browser._lock

    def disappeared(file):
        # Model a release between open and lock, without unlinking an open file on Windows.
        if not original(file):
            return False
        patch.setattr("hutch.session.os.path.samestat", lambda *_: False)
        return True

    with monkeypatch.context() as patch:
        patch.setattr(browser, "_lock", disappeared)
        assert not session._lease(page)
    assert json.loads(path.read_text())["owner"] == "gone"
    assert not session._leased


def test_no_failed_publication_leaves_a_local_owner(tmp_path, monkeypatch):
    session, page = _candidate(tmp_path, "candidate")

    def full(*args, **kwargs):
        raise OSError("out of space")

    with monkeypatch.context() as m:
        m.setattr(json, "dump", full)
        m.setattr(json, "dumps", full)
        with pytest.raises(OSError, match="space"):
            session._lease(page)
        assert not session._leased
    assert session._lease(page)
    assert session._holder("tab") == "me"
    session._release_all()


@pytest.mark.parametrize("stale", [False, True])
def test_short_write_can_be_retried_without_reusing_the_failed_owner(tmp_path, monkeypatch, stale):
    if stale:
        _stale(tmp_path)
    first, a = _candidate(tmp_path, "first")
    second, b = _candidate(tmp_path, "second")

    def interrupted(record, file, **kwargs):
        file.write('{"owner":')
        raise OSError("partial write")

    write = os.write
    with monkeypatch.context() as patch:
        patch.setattr(json, "dump", interrupted)
        patch.setattr(os, "write", lambda fd, data: write(fd, data[:8]))
        with pytest.raises(OSError):
            first._lease(a)
    assert not first._leased
    assert second._lease(b)
    assert not first._lease(a)
    second._release_all()
    assert not list((tmp_path / "hutch_leases").iterdir())


def test_incomplete_existing_record_is_not_overwritten(tmp_path):
    session, page = _candidate(tmp_path, "candidate")
    path = _stale(tmp_path)
    path.write_text('{"owner":')
    assert not session._lease(page)
    assert path.read_text() == '{"owner":'
    assert not session._leased
