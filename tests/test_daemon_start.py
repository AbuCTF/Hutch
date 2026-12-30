"""The daemon owns its socket, pool and lock for exactly one lifetime."""

import asyncio
import os
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hutch import daemon

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Unix socket daemon")


def test_a_failed_or_repeated_release_cannot_unlink_the_next_daemon(tmp_path):
    path = tmp_path / "daemon.lock"
    first, next_one, observer = (daemon._Lock(path) for _ in range(3))
    try:
        assert first.acquire() is None
        assert next_one.acquire() == str(os.getpid())
        next_one.release()
        assert path.exists()
        first.release()
        assert next_one.acquire() is None
        first.release()
        assert observer.acquire() == str(os.getpid())
    finally:
        observer.release()
        next_one.release()
        first.release()


def test_the_owner_can_change_immediately_after_close(tmp_path, monkeypatch):
    path = tmp_path / "daemon.lock"
    first, second, other = (daemon._Lock(path) for _ in range(3))
    close = os.close
    assert first.acquire() is None
    owned = first._fd

    def handover(fd):
        close(fd)
        if fd == owned:
            assert second.acquire() is None

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "close", handover)
            first.release()
        assert other.acquire() == str(os.getpid())
    finally:
        other.release()
        second.release()
        first.release()


@pytest.mark.parametrize("failure", ["short", "space", "sync"])
def test_a_failed_owner_record_leaves_no_lock_or_descriptor(tmp_path, monkeypatch, failure):
    path = tmp_path / "daemon.lock"
    claim = daemon._Lock(path)

    def full(*_):
        raise OSError("no space")

    try:
        with monkeypatch.context() as patch:
            if failure == "short":
                patch.setattr(os, "write", lambda *_: 0)
            else:
                patch.setattr(os, "fsync" if failure == "sync" else "write", full)
            with pytest.raises(OSError):
                claim.acquire()
        assert claim._fd is None and not path.exists()
        assert claim.acquire() is None
    finally:
        claim.release()


def test_release_leaves_an_unrelated_replacement_alone(tmp_path):
    path = tmp_path / "daemon.lock"
    claim = daemon._Lock(path)
    assert claim.acquire() is None
    path.unlink()
    path.write_text("other")
    claim.release()
    assert path.read_text() == "other"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daemon, "socket_path", lambda *_: "owned.sock")
    monkeypatch.setattr(daemon, "lock_path", lambda *_: "owned.lock")
    instance = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr("hutch.pool.Pool", lambda **_: instance)
    claims = []
    lock = daemon._Lock

    def capture(path):
        claims.append(lock(path))
        return claims[-1]

    monkeypatch.setattr(daemon, "_Lock", capture)
    instance.claims = claims
    try:
        yield instance
    finally:
        for claim in claims:
            if claim._fd is not None:
                claim.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["start", "cancel", "bind"])
async def test_a_failed_start_is_restartable(runtime, monkeypatch, point):
    error = OSError("no space")
    if point == "bind":
        monkeypatch.setattr(asyncio, "start_unix_server", AsyncMock(side_effect=error))
    else:
        if point == "cancel":
            error = asyncio.CancelledError()
        runtime.start.side_effect = error
    with pytest.raises(type(error)):
        await daemon.serve(".")
    runtime.stop.assert_awaited_once_with(keep_windows=True)
    assert runtime.claims[0]._fd is None
    assert not os.path.lexists("owned.sock") and not os.path.lexists("owned.lock")
    assert daemon._Lock("owned.lock").acquire() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["regular", "symlink"])
async def test_an_unrelated_file_in_the_socket_slot_survives_start(runtime, monkeypatch, tmp_path, kind):
    path = tmp_path / "owned.sock"
    if kind == "symlink":
        path.symlink_to(tmp_path / "other")
    path.write_text("preserve")
    listen = AsyncMock(side_effect=OSError("stop before accept"))
    monkeypatch.setattr(asyncio, "start_unix_server", listen)
    with pytest.raises(OSError):
        await daemon.serve(".")
    assert path.read_text() == "preserve"
    assert path.is_symlink() == (kind == "symlink")
    listen.assert_not_called()
    assert not os.path.exists("owned.lock")


@pytest.mark.asyncio
async def test_shutdown_preserves_a_new_entry_at_the_socket_path(runtime, monkeypatch, tmp_path):
    listen = asyncio.start_unix_server
    started = asyncio.Event()

    async def ready(*args, **kwargs):
        listener = await listen(*args, **kwargs)
        started.set()
        return listener

    monkeypatch.setattr(asyncio, "start_unix_server", ready)
    task = asyncio.create_task(daemon.serve("."))
    path = tmp_path / "owned.sock"
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert path.is_socket() and path.stat().st_mode & 0o777 == 0o600
        path.unlink()
        path.write_text("replacement")
    finally:
        task.cancel()
        await asyncio.wait_for(task, 5)
    assert path.read_text() == "replacement"
    runtime.stop.assert_awaited_once_with(keep_windows=True)
    assert not os.path.exists("owned.lock")


@pytest.mark.asyncio
async def test_refused_daemon_does_not_log_paths_or_drop_the_live_owner(runtime, caplog):
    claim = daemon._Lock("owned.lock")
    assert claim.acquire() is None
    await daemon.serve("private-fixture-root")
    assert "private-fixture-root" not in caplog.text
    assert str(os.getpid()) in caplog.text
    assert daemon._Lock("owned.lock").acquire() == str(os.getpid())
    runtime.start.assert_not_called()


@pytest.mark.asyncio
async def test_failed_socket_permissions_leave_no_server_or_lock(runtime, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("read only")

    monkeypatch.setattr(os, "chmod", refuse)
    with pytest.raises(PermissionError):
        await asyncio.wait_for(daemon.serve("."), 1)
    assert not os.path.lexists("owned.sock") and not os.path.lexists("owned.lock")
    runtime.stop.assert_awaited_once_with(keep_windows=True)


def test_a_record_unlinked_between_open_and_lock_cannot_win(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    path = tmp_path / "daemon.lock"
    acquire = fcntl.flock
    claim = daemon._Lock(path)

    def replace(fd, mode):
        acquire(fd, mode)
        path.unlink()
        path.write_text("replacement")

    monkeypatch.setattr(fcntl, "flock", replace)
    try:
        with pytest.raises(OSError):
            claim.acquire()
        assert claim._fd is None
    finally:
        claim.release()
    assert path.read_text() == "replacement"


@pytest.mark.asyncio
async def test_socket_changed_before_permissions_is_not_ours(runtime, tmp_path, monkeypatch):
    path = tmp_path / "owned.sock"
    listen = asyncio.start_unix_server

    async def replace(*args, **kwargs):
        server = await listen(*args, **kwargs)
        path.unlink()
        path.write_text("replacement")
        return server

    monkeypatch.setattr(asyncio, "start_unix_server", replace)
    with pytest.raises(OSError, match="socket"):
        await daemon.serve(".")
    assert path.read_text() == "replacement"
    runtime.stop.assert_awaited_once_with(keep_windows=True)
    assert not os.path.exists("owned.lock")


@pytest.mark.asyncio
async def test_a_stale_socket_left_by_a_previous_daemon_allows_restart(runtime, tmp_path):
    path = tmp_path / "owned.sock"
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_UNIX) as previous:
        previous.bind("owned.sock")
    assert path.is_socket()
    task = asyncio.create_task(daemon.serve("."))
    try:
        deadline = loop.time() + 5
        while True:
            try:
                _, writer = await asyncio.open_unix_connection("owned.sock")
            except (FileNotFoundError, ConnectionRefusedError):
                assert not task.done() and loop.time() < deadline
                await asyncio.sleep(0)
            else:
                writer.close()
                await writer.wait_closed()
                break
    finally:
        task.cancel()
        await asyncio.wait_for(task, 5)
    assert not path.exists() and not os.path.exists("owned.lock")
    runtime.stop.assert_awaited_once_with(keep_windows=True)
