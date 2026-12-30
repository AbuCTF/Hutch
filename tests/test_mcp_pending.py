"""A delayed MCP reply must stay replayable while later jobs finish."""

import asyncio

import pytest

pytest.importorskip("mcp")

from mcp import types

from hutch import Pool, mcp


async def call(server, name, **arguments):
    request = types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments))
    return (await server.request_handlers[types.CallToolRequest](request)).root


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [1, 2])
async def test_pending_id_retained_during_pressure(tmp_path, monkeypatch, capacity):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def start(pool):
        entered.set()
        await release.wait()

    def listing(pool):
        calls.append("list")
        return []

    monkeypatch.setenv("HUTCH_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(mcp, "_KEPT_CALLS", capacity)
    monkeypatch.setattr(Pool, "start", start)
    monkeypatch.setattr(Pool, "list", listing)
    server = mcp.create_mcp_server("full")
    original = asyncio.create_task(call(server, "hutch_sessions", action="list", call_id="held"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for i in range(3):
            later = await call(server, "hutch_call", command="help", call_id=f"later-{i}")
            if capacity == 1:
                assert later.isError and "busy" in later.content[0].text
            else:
                assert not later.isError
        release.set()
        result = await original
        replay = await call(server, "hutch_sessions", action="list", call_id="held")
        assert calls == ["list"]
        assert replay.content[0].text.startswith("replayed")
        assert result.content[0].text == replay.content[1].text
        conflict = await call(server, "hutch_call", command="help", call_id="held")
        assert conflict.isError and "different call" in conflict.content[0].text
        available = await call(server, "hutch_call", command="help", call_id="next")
        assert not available.isError
    finally:
        release.set()
        await asyncio.gather(original, return_exceptions=True)
        await server.hutch_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("offer", ["full", "lean", "hutch_do,hutch_events"])
async def test_all_advertised_tools_accept_an_optional_nonblank_call_id(offer):
    server = mcp.create_mcp_server(offer)
    try:
        result = await server.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))
        assert result.root.tools
        for tool in result.root.tools:
            schema = tool.inputSchema
            field = schema["properties"]["call_id"]
            assert field["type"] == "string" and field["pattern"] == r"\S"
            assert "call_id" not in schema.get("required", ())
    finally:
        await server.hutch_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["", "  ", None, False, 0])
async def test_invalid_call_id_does_not_silently_disable_deduplication(tmp_path, monkeypatch, identity):
    starts = []

    async def start(pool):
        starts.append(pool)

    monkeypatch.setenv("HUTCH_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(Pool, "start", start)
    server = mcp.create_mcp_server("hutch_sessions")
    try:
        for _ in range(2):
            response = await call(server, "hutch_sessions", action="list", call_id=identity)
            assert response.isError
        assert not starts
    finally:
        await server.hutch_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("offer", ["full", "hutch_sessions"])
async def test_a_reused_request_is_unchanged_and_replays_without_echoing_its_id(tmp_path, monkeypatch, offer):
    seen = []

    async def start(pool):
        pass

    def listing(pool):
        seen.append("list")
        return []

    monkeypatch.setenv("HUTCH_BASE_DIR", str(tmp_path))
    monkeypatch.setattr(Pool, "start", start)
    monkeypatch.setattr(Pool, "list", listing)
    server = mcp.create_mcp_server(offer)
    identity = "fixture-identifier"
    arguments = {"action": "list", "call_id": identity}
    request = types.CallToolRequest(method="tools/call",
                                    params=types.CallToolRequestParams(name="hutch_sessions", arguments=arguments))
    try:
        handle = server.request_handlers[types.CallToolRequest]
        first, second = (await handle(request)).root, (await handle(request)).root
        assert request.params.arguments == {"action": "list", "call_id": identity}
        assert not first.isError and not second.isError and seen == ["list"]
        assert second.content[0].text.startswith("replayed")
        conflict = await call(server, "hutch_sessions", action="close", call_id=identity)
        assert conflict.isError and "different call" in conflict.content[0].text
        for response in (second, conflict):
            assert identity not in response.content[0].text
    finally:
        await server.hutch_stop()
