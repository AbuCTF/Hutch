"""A delayed MCP reply must stay replayable while later jobs finish."""

import asyncio

import pytest

pytest.importorskip("mcp")

from mcp import types  # noqa: E402

from hutch import Pool, mcp  # noqa: E402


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
