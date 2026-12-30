"""Exercise the opt-in daemon on a disposable Unix socket with a local command ledger."""

import asyncio
import contextlib
import json
import os
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from hutch import daemon

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="requires Unix sockets")]


@pytest_asyncio.fixture
async def server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daemon, "socket_path", lambda *_: "test.sock")
    monkeypatch.setattr(daemon, "lock_path", lambda *_: "test.lock")
    start = asyncio.start_unix_server
    ready, connected = asyncio.Event(), asyncio.Event()
    state = SimpleNamespace(order=[], release=asyncio.Event(), busy=asyncio.Event(), peers=[])
    state.cleaning, state.cleaned = asyncio.Event(), asyncio.Event()

    async def listen(handle, *args, **kw):
        def accepted(reader, writer):
            state.peers.append(writer)
            connected.set()
            return handle(reader, writer)

        listener = await start(accepted, *args, **kw)
        ready.set()
        return listener

    async def stop(**_):
        state.order.append("stop")

    async def dispatch(pool, req, *_):
        state.order.append("call")
        try:
            if req.get("hold"):
                state.busy.set()
                await state.release.wait()
            if req.get("large"):
                return {"ok": True, "result": "x" * 1024 * 1024}
            if req.get("broken_result"):
                result = {}
                result["cycle"] = result
                return {"ok": True, "result": result}
            return {"ok": True, "result": req.get("data", "done")}
        finally:
            if req.get("slow_cleanup"):
                state.cleaning.set()
                await state.cleaned.wait()
            state.order.append("finish")

    monkeypatch.setattr(daemon, "_dispatch", dispatch)
    monkeypatch.setattr(asyncio, "start_unix_server", listen)
    monkeypatch.setattr("hutch.pool.Pool", lambda **_: SimpleNamespace(start=AsyncMock(), stop=stop))
    task = state.task = asyncio.create_task(daemon.serve(str(tmp_path)))
    clients = []

    async def connect():
        connected.clear()
        reader, writer = await asyncio.open_unix_connection("test.sock")
        clients.append(writer)
        await asyncio.wait_for(connected.wait(), 5)
        return reader, writer

    state.connect = connect
    try:
        await asyncio.wait_for(ready.wait(), 5)
        yield state
    finally:
        state.release.set()
        state.cleaned.set()
        for writer in clients:
            writer.close()
        if not task.done():
            task.cancel()
        if not task.cancelled():
            await asyncio.wait_for(task, 5)
        for writer in clients + state.peers:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


@pytest.mark.parametrize("frame", [b'{"op":"call"}', b'{"op":"call"', b'{"op":bad}\n',
                                   b'{"v":"' + b"x" * 65536 + b'"}\n'],
                         ids=["unterminated", "truncated", "invalid", "oversized"])
async def test_only_complete_requests_can_be_dispatched(server, frame):
    reader, writer = await server.connect()
    writer.write(frame)
    writer.write_eof()
    line = await asyncio.wait_for(reader.readline(), 5)
    assert not server.order
    reply = json.loads(line)
    assert reply["ok"] is False and "daemon_request_" in reply["error"]
    assert "not sent" in reply["error"] or "not run" in reply["error"]


async def test_above_limit_result_is_not_an_invitation_to_replay(server, monkeypatch):
    monkeypatch.setattr(daemon, "_REPLY_LIMIT", 256)
    reader, writer = await server.connect()
    writer.write(json.dumps({"data": "private-fixture-value" * 100}).encode() + b"\n")
    line = await asyncio.wait_for(reader.readline(), 5)
    assert len(line) <= 257
    reply = json.loads(line)
    assert reply["ok"] is False and "daemon_reply_too_large" in reply["error"]
    assert b"private-fixture-value" not in line
    assert server.order == ["call", "finish"]


async def test_empty_connection_is_closed_explicitly(server):
    reader, writer = await server.connect()
    writer.write_eof()
    assert await asyncio.wait_for(reader.read(), 2) == b""
    assert server.peers[0].is_closing()
    assert not server.order


async def test_a_result_encoding_failure_keeps_the_dispatch_boundary(server):
    reader, writer = await server.connect()
    writer.write(b'{"broken_result": true}\n')
    response = json.loads(await asyncio.wait_for(reader.readline(), 5))
    assert response["ok"] is False and "daemon_reply_invalid" in response["error"]
    assert server.order == ["call", "finish"]


async def test_shutdown_ends_idle_and_inflight_connections_before_the_pool(server):
    idle, _ = await server.connect()
    working, writer = await server.connect()
    writer.write(b'{"hold": true}\n')
    await asyncio.wait_for(server.busy.wait(), 5)
    server.task.cancel()
    await asyncio.wait_for(server.task, 5)
    assert server.order == ["call", "finish", "stop"]
    assert all(peer.is_closing() for peer in server.peers)
    for reader in (idle, working):
        assert await asyncio.wait_for(reader.read(), 2) == b""
    assert not os.path.exists("test.sock")


async def test_complete_request_delivers_one_receipt_then_closes(server):
    reader, writer = await server.connect()
    writer.write(b'{"op":"call"}\n{"op":"call"}\n')
    response = await asyncio.wait_for(reader.read(), 5)
    assert json.loads(response) == {"ok": True, "result": "done"}
    assert server.order == ["call", "finish"]


async def test_an_idle_request_expires_without_dispatch(server, monkeypatch):
    monkeypatch.setattr(daemon, "_FRAME_TIMEOUT", 0.02, raising=False)
    reader, writer = await server.connect()
    writer.write(b'{"op":')
    line = await asyncio.wait_for(reader.readline(), 2)
    assert "daemon_request_timeout" in json.loads(line)["error"]
    assert server.order == []


async def test_a_complete_call_is_not_limited_by_the_request_transfer_timer(server, monkeypatch):
    monkeypatch.setattr(daemon, "_FRAME_TIMEOUT", 0.05, raising=False)
    reader, writer = await server.connect()
    writer.write(b'{"hold": true}\n')
    await asyncio.wait_for(server.busy.wait(), 5)
    await asyncio.sleep(0.1)
    assert server.order == ["call"]
    server.release.set()
    assert json.loads(await asyncio.wait_for(reader.readline(), 5))["result"] == "done"
    assert server.order == ["call", "finish"]


async def test_shutdown_cannot_wait_for_a_client_that_stopped_reading(server):
    _, client = await server.connect()
    peer, = server.peers
    peer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    written, write = asyncio.Event(), peer.write

    def send(data):
        write(data)
        written.set()

    peer.write = send
    try:
        client.write(b'{"large": true}\n')
        await asyncio.wait_for(written.wait(), 5)
        assert peer.transport.get_write_buffer_size() > 0
        server.task.cancel()
        done, _ = await asyncio.wait({server.task}, timeout=2)
        assert server.task in done
        assert peer.is_closing() and peer.transport.get_write_buffer_size() == 0
    finally:
        client.transport.abort()


async def test_another_cancellation_cannot_abandon_command_cleanup(server):
    _, client = await server.connect()
    client.write(b'{"hold": true, "slow_cleanup": true}\n')
    await asyncio.wait_for(server.busy.wait(), 5)
    server.task.cancel()
    await asyncio.wait_for(server.cleaning.wait(), 5)
    server.task.cancel()
    await asyncio.sleep(0)
    assert server.order == ["call"] and not server.task.done()
    server.cleaned.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(server.task, 5)
    assert server.order == ["call", "finish", "stop"]
    assert not os.path.exists("test.sock")
