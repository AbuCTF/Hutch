"""A refusal is inconclusive. Never repeat it as an unrestricted command."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hutch import Session
from hutch.errors import UsageError


def _reader(tmp_path, responses):
    session = Session("reader", str(tmp_path), headless=True)
    channel = AsyncMock()
    channel.send.side_effect = responses
    page = Mock()
    page.context.new_cdp_session = AsyncMock(return_value=channel)
    return session, page, channel


@pytest.mark.asyncio
@pytest.mark.parametrize("function", [False, True])
async def test_read_refusal_does_not_guess_or_retry(tmp_path, function):
    expression = "document.getElementById('nothing')"
    refused = {"exceptionDetails": {"exception": {
        "description": "EvalError: Possible side-effect in debug-evaluate\n    at page-data:1"
    }}}
    responses = [{"result": {"type": "function"}}, refused] if function else [refused]
    session, page, channel = _reader(tmp_path, responses)
    if function:
        expression = f"() => {expression}"
    with pytest.raises(UsageError) as error:
        await session._look_up(page, expression)
    assert channel.send.await_count == len(responses)
    for method, args in (call.args for call in channel.send.await_args_list):
        assert method == "Runtime.evaluate"
        assert args["throwOnSideEffect"] is True and args["timeout"] == 5000
    channel.detach.assert_awaited_once_with()
    page.evaluate.assert_not_called()
    message = str(error.value)
    assert "page-data" not in message and "stopped before it did" in message
    assert "could not rule out" in message and "look or find" in message


@pytest.mark.asyncio
async def test_read_null_is_distinct_from_refusal(tmp_path):
    session, page, channel = _reader(tmp_path, [{"result": {"type": "object", "subtype": "null", "value": None}}])
    assert await session._look_up(page, "document.getElementById('missing')") is None
    channel.detach.assert_awaited_once_with()
    assert channel.send.await_count == 1


@pytest.mark.asyncio
async def test_read_cancellation_detaches_the_inspector(tmp_path):
    started = asyncio.Event()

    async def waiting(*args):
        started.set()
        await asyncio.Future()

    session, page, channel = _reader(tmp_path, waiting)
    read = asyncio.create_task(session._look_up(page, "document.title"))
    await asyncio.wait_for(started.wait(), 2)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    channel.detach.assert_awaited_once_with()
    assert channel.send.await_count == 1
