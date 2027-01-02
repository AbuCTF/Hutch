"""Late capture work must not restore data the caller has already cleared."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hutch.context import Context


def _exchange():
    request = Mock(url="http://127.0.0.1/document", method="GET", headers={}, resource_type="document",
                   post_data=None, redirected_from=None, frame=None, timing={}, sizes=AsyncMock(return_value={}))
    response = SimpleNamespace(request=request, url=request.url, status=200, from_service_worker=False,
                               headers={"content-type": "text/html"}, body=AsyncMock(return_value=b"document"),
                               server_addr=AsyncMock(return_value=None), headers_array=AsyncMock(return_value=[]))
    return request, response


@pytest.mark.asyncio
async def test_eviction_releases_bodies_even_before_timing_arrives():
    ctx = Context(network_cap=1)
    old, first = _exchange()
    new, second = _exchange()
    for request, response in ((old, first), (new, second)):
        ctx._on_request(request)
        await ctx._on_response(response)
    assert ctx._answered[old].response_body is None
    assert ctx._answered[new].response_body == "document"
    await ctx._on_finished(old)
    assert ctx.body_bytes == 8 and old not in ctx._answered


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [{"body_budget": 0}, {"network_cap": 0}])
async def test_zero_budget_reads_a_body_only_for_an_explicit_observer(limit):
    ctx = Context(**limit)
    request, response = _exchange()
    request.post_data = "transient"
    ctx._on_request(request)
    assert ctx._pending[request].request_body is None
    await ctx._on_response(response)
    response.body.assert_not_awaited()
    observer = Mock()
    ctx.set_response_observer(observer)
    request, response = _exchange()
    ctx._on_request(request)
    await ctx._on_response(response)
    observer.observe.assert_called_once_with(ctx._answered[request], "document")
    assert ctx.body_bytes == 0 and ctx._answered[request].response_body is None


@pytest.mark.asyncio
async def test_clear_releases_both_orders_of_unpaired_network_events():
    ctx = Context()
    first, response = _exchange()
    other, _ = _exchange()
    ctx._on_request(first)
    await ctx._on_response(response)
    ctx._on_request(other)
    await ctx._on_finished(other)
    assert ctx._answered[first].response_body == "document" and other in ctx._finished_early
    assert ctx.body_bytes and ctx.last_activity
    cursor = ctx.cursor
    ctx.clear()
    assert not ctx._answered and not ctx._finished_early and not ctx._pending and not ctx._open
    assert not ctx.network and not ctx.body_bytes and not ctx.last_activity
    assert ctx.cursor == cursor


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["headers", "body", "timing"])
async def test_clear_during_response_does_not_publish_old_capture(stage):
    ctx = Context()
    request, response = _exchange()
    started, release = asyncio.Event(), asyncio.Event()
    delivered = []
    observer = Mock()
    ctx.subscribe(lambda event, entry: delivered.append(entry))
    ctx._on_request(request)

    async def block():
        started.set()
        await release.wait()
        return {"headers": [], "body": b"old", "timing": {}}[stage]

    if stage == "timing":
        request.sizes = block
        await ctx._on_finished(request)
    elif stage == "headers":
        response.headers_array = block
    else:
        response.body = block
    task = asyncio.create_task(ctx._on_response(response))
    try:
        await asyncio.wait_for(started.wait(), 2)
        ctx.clear()
        ctx.set_response_observer(observer)
    finally:
        release.set()
        await task
    assert not delivered and not ctx.network and not ctx.body_bytes
    assert not ctx._answered and not ctx._finished_early
    observer.observe.assert_not_called()

    current, reply = _exchange()
    ctx._on_request(current)
    await ctx._on_response(reply)
    await ctx._on_finished(current)
    assert delivered == ctx.network.all() and len(delivered) == 1
    observer.observe.assert_called_once_with(delivered[0], "document")


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, 8192])
async def test_full_observer_does_not_request_extra_bodies(tmp_path, budget):
    from hutch.response_hook import ResponseHook

    # Fill the queue synchronously, before the worker takes its first item.
    path = tmp_path / "marker"
    path.write_text("fixture")
    observer = ResponseHook("local", "http://127.0.0.1:1/unused", str(path), queue_size=1)
    observer._post = AsyncMock()
    ctx = Context(body_budget=budget)
    ctx.set_response_observer(observer)
    assert observer.start()
    try:
        request, response = _exchange()
        assert observer.observe(response, "accepted")
        ctx._on_request(request)
        await ctx._on_response(response)
        assert observer.dropped == 1
        if budget:
            response.body.assert_awaited_once()
            assert ctx._answered[request].response_body == "document"
        else:
            response.body.assert_not_awaited()
            assert ctx._answered[request].response_body is None
    finally:
        await observer.stop(drain_timeout=2)
    observer._post.assert_awaited_once()
