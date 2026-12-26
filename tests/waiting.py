"""Waiting in a test for another thread, without hanging if it never comes."""

import asyncio
import threading
from typing import Any


async def until_set(
    event: threading.Event, task: asyncio.Future[Any], seconds: float = 10
) -> None:
    """Wait until another thread sets ``event``, failing at once if ``task``
    ends first, as it would if it never got that far, or after ``seconds``.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not event.is_set():
        if task.done():
            task.result()  # raises what ended it
            raise AssertionError('The task ended before it got there')
        if loop.time() > deadline:
            raise AssertionError(f'Not there after {seconds} seconds')
        await asyncio.sleep(0.01)
