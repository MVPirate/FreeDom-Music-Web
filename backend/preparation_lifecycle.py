"""Lifetime of request-owned background playback preparation."""

import asyncio


class PreparationDisconnected(Exception):
    """The browser stopped waiting for a speculative preparation."""


async def wait_for_preparation(operation, disconnected=None, *, poll_interval=0.2):
    if disconnected is None:
        return await operation

    task = asyncio.create_task(operation)
    try:
        while not task.done():
            await asyncio.wait((task,), timeout=poll_interval)
            if not task.done() and await disconnected() and not task.done():
                raise PreparationDisconnected
        return task.result()
    finally:
        if not task.done():
            # Only cancel this waiter. external_playback.prepare owns the shared
            # probe and keeps it alive if a foreground Play has promoted it.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
