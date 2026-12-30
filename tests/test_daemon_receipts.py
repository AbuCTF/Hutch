"""A lost daemon receipt must never cause a second dispatch in the CLI process."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import cli, daemon

pytestmark = pytest.mark.asyncio


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    # A short relative name works even with long checkout paths on macOS.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daemon, "socket_path", lambda *_: "fixture.sock")
    monkeypatch.setenv("HUTCH_DAEMON", "1")
    monkeypatch.delenv("HUTCH_NO_DAEMON", raising=False)
    monkeypatch.setattr(daemon, "_spawn_daemon", lambda *_: pytest.fail("unexpected daemon launch"))
    return SimpleNamespace(base_dir=str(tmp_path), name="local", tab=None)


@pytest.mark.skipif(os.name == "nt", reason="the CLI daemon requires Unix sockets")
@pytest.mark.parametrize("reply", ["small", "large", "lost", "partial", "unterminated", "invalid", "missing", "wrong_type"])
async def test_the_cli_dispatches_a_write_once_across_the_socket(isolated, monkeypatch, reply):
    calls = []
    finished = asyncio.Event()
    page = "x" * (128 * 1024 if reply == "large" else 5)
    result = {"ok": True, "done": 1, "page": page}

    async def accept(reader, writer):
        try:
            request = json.loads(await reader.readline())
            calls.append(request["positional"])
            complete = json.dumps({"ok": True, "result": result}).encode()
            data = {"lost": b"", "partial": b'{"ok":true,"result":', "unterminated": complete,
                    "invalid": b"not json\n", "missing": b'{"ok":true}\n',
                    "wrong_type": b'{"ok":"yes","result":null}\n'}.get(reply, complete + b"\n")
            writer.write(data)
            await writer.drain()
        finally:
            writer.close()
            finished.set()

    async def repeat(action):
        calls.append([action])
        return result

    monkeypatch.setattr(cli, "_load", lambda *_: SimpleNamespace(endpoint="fixture"))
    pool = Mock(get=AsyncMock(return_value=SimpleNamespace(do=repeat)))
    steps = ['click "Save"']
    async with await asyncio.start_unix_server(accept, path="fixture.sock"):
        try:
            run = cli._drive(pool, isolated, "do", {}, steps)
            if reply in ("small", "large"):
                assert await run == result
            else:
                with pytest.raises(RuntimeError, match="daemon_outcome_unknown"):
                    await run
        finally:
            await asyncio.wait_for(finished.wait(), 5)
            assert calls == [steps]
            pool.get.assert_not_awaited()


def _connection(monkeypatch, data=b'{"ok":true,"result":null}\n'):
    reader = asyncio.StreamReader()
    if data is not None:
        reader.feed_data(data)
        reader.feed_eof()
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    monkeypatch.setattr(daemon, "_dial", AsyncMock(return_value=(reader, writer)))
    return writer


@pytest.mark.parametrize("stage", ["write", "drain", "too_large"])
async def test_an_uncertain_dispatch_is_not_a_fallback_or_a_log_of_the_request(isolated, monkeypatch, caplog, stage):
    private = "private-fixture-value"
    writer = _connection(monkeypatch, b"x" * 70000 + b"\n")
    if stage != "too_large":
        getattr(writer, stage).side_effect = ConnectionError(private)
    verdict, message = await daemon.call(isolated.base_dir, "local", "do", {}, [private])
    assert verdict == "error" and "daemon_outcome_unknown" in message
    assert private not in message and private not in caplog.text
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.parametrize("blocked", ["drain", "receipt"])
async def test_cancelled_call_closes_its_connection_and_stays_cancelled(isolated, monkeypatch, blocked):
    writer = _connection(monkeypatch, None)
    started = asyncio.Event()

    async def drain():
        started.set()
        if blocked == "drain":
            await asyncio.Event().wait()

    writer.drain.side_effect = drain
    task = asyncio.create_task(daemon.call(isolated.base_dir, "local", "do", {}, ["look"]))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    writer.write.assert_called_once()
    writer.close.assert_called_once()
    writer.wait_closed.assert_awaited_once()


@pytest.mark.parametrize("payload", ["x" * 65536, object()], ids=["too_big", "invalid"])
async def test_an_unsendable_call_stops_before_connecting(isolated, monkeypatch, payload):
    dial = AsyncMock(side_effect=RuntimeError("unexpected dial"))
    monkeypatch.setattr(daemon, "_dial", dial)
    verdict, message = await daemon.call(isolated.base_dir, "local", "do", {}, [payload])
    dial.assert_not_awaited()
    assert verdict == "error" and "not sent" in message


async def test_unavailable_before_dispatch_still_allows_the_original_fallback(isolated, monkeypatch, caplog):
    monkeypatch.setattr(daemon, "_dial", AsyncMock(side_effect=OSError("private-fixture-value")))
    verdict, result = await daemon.call(isolated.base_dir, "local", "do", {}, ["look"])
    assert verdict == "fallback" and result is None and "in-process" in caplog.text
    assert "private-fixture-value" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="the CLI daemon requires Unix sockets")
async def test_only_an_explicit_fallback_can_start_a_per_process_call(isolated, monkeypatch):
    monkeypatch.setattr(daemon, "call", AsyncMock(return_value=("other", None)))
    monkeypatch.setattr(cli, "_load", lambda *_: pytest.fail("repeated command"))
    with pytest.raises(RuntimeError, match="daemon_outcome_unknown"):
        await cli._drive(Mock(), isolated, "do", {}, ['click "Save"'])


@pytest.mark.parametrize("reply, expected", [(b'{"ok":true,"result":null}\n', ("ok", None)),
                                              (b'{"ok":false,"error":"rejected"}\n', ("error", "rejected"))])
async def test_a_complete_receipt_preserves_the_daemon_result(isolated, monkeypatch, reply, expected):
    writer = _connection(monkeypatch, reply)
    assert await daemon.call(isolated.base_dir, "local", "do", {}, ["look"]) == expected
    writer.write.assert_called_once()
    writer.close.assert_called_once()


async def test_request_limit_counts_serialized_bytes_and_excludes_the_newline(isolated, monkeypatch):
    writer = _connection(monkeypatch)
    args = (isolated.base_dir, "local", "do", {})
    assert await daemon.call(*args, [""]) == ("ok", None)
    overhead = len(writer.write.call_args.args[0]) - 1
    writer = _connection(monkeypatch)
    exact = "x" * (65536 - overhead)
    assert await daemon.call(*args, [exact]) == ("ok", None)
    assert len(writer.write.call_args.args[0]) == 65537
    for value in (exact + "x", "文" * 16000):
        writer = _connection(monkeypatch)
        status, reason = await daemon.call(*args, [value])
        assert status == "error" and "daemon_request_too_large" in reason
        writer.write.assert_not_called()
