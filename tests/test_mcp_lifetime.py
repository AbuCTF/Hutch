"""An MCP client may disappear while an action or a driver is starting."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("mcp")

from mcp import types

from hutch import mcp

pytestmark = pytest.mark.asyncio


async def _call(server, **arguments):
    request = types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name="hutch_sessions", arguments=arguments)
    )
    return (await server.request_handlers[types.CallToolRequest](request)).root


@pytest.fixture
def pool(monkeypatch):
    instance = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(), close=AsyncMock(), list=Mock(return_value=[]),
                               get=AsyncMock(side_effect=KeyError), _sessions={})
    monkeypatch.setattr("hutch.pool.Pool", lambda: instance)
    return instance


@pytest.mark.parametrize("mode", ["error", "cancel"])
async def test_a_failed_mcp_start_stops_the_unpublished_pool(pool, mode):
    server = mcp.create_mcp_server("full")
    pool.start.side_effect = [asyncio.CancelledError() if mode == "cancel" else OSError(), None]
    try:
        if mode == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await _call(server, action="list")
        else:
            assert (await _call(server, action="list")).isError
        pool.stop.assert_awaited_once_with(keep_windows=True)
        assert not (await _call(server, action="list")).isError
    finally:
        await server.hutch_stop()
    assert pool.stop.await_count == 2
    pool.list.assert_called_once()


@pytest.mark.parametrize("phase", ["start", "command"])
@pytest.mark.parametrize("tracked", [True, False])
async def test_shutdown_drains_every_call_before_closing_its_pool(pool, phase, tracked):
    server = mcp.create_mcp_server("full")
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []

    async def work(*_):
        entered.set()
        try:
            await release.wait()
            order.append("dispatched")
        finally:
            await asyncio.sleep(0)
            order.append("finished")
            finished.set()

    async def close_pool(**_):
        order.append("stop")

    pool.stop.side_effect = close_pool
    (pool.start if phase == "start" else pool.close).side_effect = work
    identity = {"call_id": "work"} if tracked else {}
    task = asyncio.create_task(_call(server, action="close", name="local", **identity))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if tracked:
            task.cancel()  # A disconnected caller leaves its joinable work running.
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not finished.is_set()
        await asyncio.wait_for(server.hutch_stop(), 5)
        assert order == ["finished", "stop"]
        assert task.done()
        pool.stop.assert_awaited_once_with(keep_windows=True)
        if phase == "start":
            pool.close.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(finished.wait(), 5)
        await server.hutch_stop()


async def test_concurrent_stops_join_the_same_cleanup_even_when_one_wait_is_cancelled(pool):
    server = mcp.create_mcp_server("full")
    assert not (await _call(server, action="list")).isError
    closing, release = asyncio.Event(), asyncio.Event()

    async def stop(**_):
        closing.set()
        await release.wait()

    pool.stop.side_effect = stop
    first = asyncio.create_task(server.hutch_stop())
    waiters = [first]
    try:
        await asyncio.wait_for(closing.wait(), 5)
        second = asyncio.create_task(server.hutch_stop())
        waiters.append(second)
        await asyncio.sleep(0)
        assert not second.done()
        reply = await _call(server, action="list")
        assert reply.isError and "stopped" in reply.content[0].text
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
    finally:
        release.set()
        await asyncio.gather(*waiters, return_exceptions=True)
    await second
    pool.stop.assert_awaited_once_with(keep_windows=True)


async def test_a_stopped_server_cannot_reopen_the_browser_or_replay_cached_results(pool):
    server = mcp.create_mcp_server("full")
    assert not (await _call(server, action="list", call_id="first")).isError
    await server.hutch_stop()
    for identity in ({}, {"call_id": "new"}, {"call_id": "first"}):
        reply = await _call(server, action="list", **identity)
        assert reply.isError and "stopped" in reply.content[0].text
    pool.start.assert_awaited_once()
    pool.list.assert_called_once()
    pool.stop.assert_awaited_once_with(keep_windows=True)


@pytest.mark.parametrize("error", [True, False])
async def test_a_retry_joins_a_call_after_its_first_caller_disconnects(pool, error):
    server = mcp.create_mcp_server("full")
    entered, release = asyncio.Event(), asyncio.Event()

    async def close(_):
        entered.set()
        await release.wait()
        if error:
            raise mcp.NotReady("already closed")

    pool.close.side_effect = close
    args = {"action": "close", "name": "local", "call_id": "item"}
    first = asyncio.create_task(_call(server, **args))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retry = asyncio.create_task(_call(server, **args))
        await asyncio.sleep(0)
        release.set()
        reply = await asyncio.wait_for(retry, 5)
        assert bool(reply.isError) == error
        assert "replayed" in reply.content[0].text
        assert ("already closed" if error else '"closed"') in " ".join(c.text for c in reply.content)
        pool.close.assert_awaited_once_with("local")
    finally:
        release.set()
        await server.hutch_stop()


async def test_cancelling_without_an_id_unwinds_the_active_command(pool):
    server = mcp.create_mcp_server("full")
    entered, finished = asyncio.Event(), asyncio.Event()

    async def wait(_):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            finished.set()

    pool.close.side_effect = wait
    task = asyncio.create_task(_call(server, action="close", name="local"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert not (await _call(server, action="list")).isError
    finally:
        await server.hutch_stop()
