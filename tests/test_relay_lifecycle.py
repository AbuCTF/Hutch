import asyncio

import pytest

from hutch.pipe import Relay


@pytest.mark.asyncio
async def test_unanswered_calls_release_waiters_without_losing_other_replies():
    relay = Relay(None, None)
    relay._loop = asyncio.get_running_loop()
    survivor = asyncio.create_task(relay.call("Browser.getVersion"))
    abandoned = [asyncio.create_task(relay.call("Browser.getVersion")) for _ in range(100)]
    await asyncio.sleep(0)
    assert len(relay._waiting) == 101
    for task in abandoned:
        task.cancel()
    results = await asyncio.gather(*abandoned, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    with pytest.raises(asyncio.TimeoutError):
        await relay.call("Browser.getVersion", timeout=.01)
    count = len(relay._waiting)
    relay._arrived([b'{"id":2,"result":{}}', b'{"id":1,"result":{"ok":true}}'])
    assert await survivor == {"ok": True}
    assert count == 1 and not relay._waiting


@pytest.mark.asyncio
async def test_relay_serialization_failure_does_not_register_a_waiter():
    relay = Relay(None, None)
    relay._loop = asyncio.get_running_loop()
    with pytest.raises(TypeError):
        await relay.call("Example", {"bad": object()})
    assert not relay._waiting
