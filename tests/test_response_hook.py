import asyncio
import json
import logging
from dataclasses import dataclass

import pytest
from aiohttp import web

from hutch.response_hook import BODY_MAX, REQUEST_MAX, ResponseHook


@dataclass
class FakeResponse:
    resource_type: str
    body: str
    status: int | None = 200


class StubServer:

    def __init__(self, status=204, gate=None):
        self.status = status
        self.gate = gate
        self.calls = []
        self.started = asyncio.Event()
        self.runner = None
        self.url = None

    async def __aenter__(self):
        app = web.Application(client_max_size=REQUEST_MAX + 1)
        app.router.add_post("/observe", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/observe"
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    async def handle(self, request):
        raw = await request.read()
        self.calls.append({
            "body": raw,
            "json": json.loads(raw),
            "token": request.headers.get("X-TelOS-Response-Token"),
        })
        self.started.set()
        if self.gate:
            await self.gate.wait()
        return web.Response(status=self.status)


def token_file(tmp_path):
    path = tmp_path / "token"
    path.write_text(" secret-token \n")
    path.chmod(0o600)
    return str(path)


@pytest.mark.asyncio
@pytest.mark.parametrize("resource_type", ["document", "xhr", "fetch"])
async def test_posts_exact_json_and_token(tmp_path, resource_type):
    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path))
        assert hook.start()
        assert hook.observe(FakeResponse(resource_type, "hello", 201))
        await hook.stop(drain_timeout=2)

    assert len(server.calls) == 1
    call = server.calls[0]
    assert call["token"] == "secret-token"
    assert call["json"] == {"program_id": "program-1", "body": "hello", "status": 201}
    assert set(call["json"]) == {"program_id", "body", "status"}


@pytest.mark.asyncio
async def test_skips_non_text_resource_types(tmp_path):
    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path))
        hook.start()
        for kind in ("image", "media", "font", "script", "stylesheet"):
            assert not hook.observe(FakeResponse(kind, "not observed"))
        await hook.stop(drain_timeout=2)

    assert server.calls == []


@pytest.mark.asyncio
async def test_truncates_body_and_total_request(tmp_path):
    body = "\x00" * BODY_MAX + "\N{SNOWMAN}" * BODY_MAX
    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path))
        hook.start()
        hook.observe(FakeResponse("fetch", body))
        await hook.stop(drain_timeout=2)

    call = server.calls[0]
    assert len(call["json"]["body"].encode("utf-8")) <= BODY_MAX
    assert len(call["body"]) <= REQUEST_MAX
    assert call["json"]["body"].encode("utf-8").decode("utf-8") == call["json"]["body"]


@pytest.mark.asyncio
async def test_off_by_default_has_no_worker(tmp_path):
    hook = ResponseHook(None, "http://127.0.0.1:1/observe", token_file(tmp_path))
    assert not hook.start()
    assert hook.worker is None
    assert not hook.enabled
    assert not hook.observe(FakeResponse("document", "hello"))


@pytest.mark.asyncio
async def test_queue_overflow_drops_without_blocking(tmp_path):
    gate = asyncio.Event()
    async with StubServer(gate=gate) as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path), queue_size=1)
        hook.start()
        hook.observe(FakeResponse("xhr", "first"))
        await asyncio.wait_for(server.started.wait(), 1)
        hook.observe(FakeResponse("xhr", "second"))
        before = asyncio.get_running_loop().time()
        assert not hook.observe(FakeResponse("xhr", "dropped"))
        assert asyncio.get_running_loop().time() - before < 0.05
        assert hook.dropped == 1
        gate.set()
        await hook.stop(drain_timeout=2)

    assert [call["json"]["body"] for call in server.calls] == ["first", "second"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "bad token"), (403, "program not approved/active")],
)
async def test_auth_failures_are_logged_and_do_not_raise(tmp_path, caplog, status, message):
    caplog.set_level(logging.WARNING, logger="hutch.response_hook")
    async with StubServer(status=status) as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path))
        hook.start()
        hook.observe(FakeResponse("document", "secret body"))
        hook.observe(FakeResponse("document", "another secret body"))
        await hook.stop(drain_timeout=2)

    matches = [record.message for record in caplog.records if message in record.message]
    assert len(matches) == 1
    assert all("secret body" not in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_missing_token_disables_cleanly(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="hutch.response_hook")
    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, str(tmp_path / "missing"))
        assert not hook.start()
        assert not hook.enabled
        assert hook.worker is None
        assert not hook.observe(FakeResponse("document", "hello"))

    assert server.calls == []
    assert sum("token-missing" in record.message for record in caplog.records) == 1


@pytest.mark.asyncio
async def test_full_hook_counts_drops_without_reading_or_copying(tmp_path):
    class Text(str):
        def encode(self, *args, **kwargs):
            pytest.fail("encoded a body for a full queue")

    class Data(bytes):
        def decode(self, *args, **kwargs):
            pytest.fail("decoded a body for a full queue")

    class Pending:
        resource_type = "fetch"

        async def body(self):
            pytest.fail("read a body for a full queue")

    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path), queue_size=1)
        hook.start()
        try:
            assert hook.observe(FakeResponse("xhr", "one"))
            assert not hook.observe(FakeResponse("fetch", Text("two")))
            assert not hook.observe(FakeResponse("xhr", Data(b"three")))
            assert not await hook.observe_response(Pending())
            assert not hook.observe(FakeResponse("image", "ignored"))
            assert hook.dropped == 3
        finally:
            await hook.stop(drain_timeout=2)
    assert [call["json"]["body"] for call in server.calls] == ["one"]


@pytest.mark.asyncio
async def test_drop_warning_is_coalesced_outside_the_producer(tmp_path):
    calls = []
    producing = True

    class Logger:
        def warning(self, message, *args):
            calls.append((producing, message % args))

    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path), queue_size=1, logger=Logger())
        hook.start()
        try:
            assert hook.observe(FakeResponse("xhr", "one"))
            for _ in range(1000):
                assert not hook.observe(FakeResponse("xhr", "private text"))
            assert hook.dropped == 1000
            assert not calls
        finally:
            producing = False
            await hook.stop(drain_timeout=2)
    assert len(calls) == 1 and not calls[0][0]
    assert "enqueue-drop" in calls[0][1] and "private text" not in calls[0][1]


@pytest.mark.asyncio
async def test_capacity_can_change_while_reading_the_response(tmp_path):
    async with StubServer() as server:
        hook = ResponseHook("program-1", server.url, token_file(tmp_path), queue_size=1)

        class Response:
            resource_type = "fetch"

            async def body(self):
                assert hook.observe(FakeResponse("xhr", "first"))
                return "later"

        assert hook.start()
        try:
            assert not await hook.observe_response(Response())
            assert hook.dropped == 1
        finally:
            await hook.stop(drain_timeout=2)
    assert [call["json"]["body"] for call in server.calls] == ["first"]


@pytest.mark.asyncio
async def test_failed_post_still_reports_overflow_once(tmp_path, caplog):
    async def failed(*args):
        raise OSError("fixture unavailable")

    hook = ResponseHook("program-1", "http://127.0.0.1:1/unused", token_file(tmp_path), queue_size=1)
    hook._post = failed
    assert hook.start()
    try:
        assert hook.observe(FakeResponse("document", "first"))
        assert not hook.observe(FakeResponse("document", "second"))
    finally:
        await hook.stop(drain_timeout=2)
    assert sum("enqueue-drop" in record.message for record in caplog.records) == 1
    assert sum("worker-exception" in record.message for record in caplog.records) == 1
