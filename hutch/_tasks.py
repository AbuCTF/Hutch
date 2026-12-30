"""Cancellation cleanup for work that must finish before releasing a session."""

import asyncio


async def cancel_and_drain(*tasks):
    """Stop owned tasks, consume late failures and propagate repeated cancellation."""
    for task in tasks:
        task.cancel()
    await drain(*tasks)


async def drain(*tasks):
    """Let owned tasks finish their cleanup even if the caller is cancelled again."""
    interrupted = None
    while any(not task.done() for task in tasks):
        try:
            await asyncio.wait(tasks)
        except asyncio.CancelledError as exc:
            interrupted = exc
    for task in tasks:
        if not task.cancelled():
            task.exception()
    if interrupted is not None:
        raise interrupted
