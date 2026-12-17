"""Shutting down in steps that don't depend on each other.

Each step runs within a time limit. One that fails, or runs out of time, is
logged and the next still runs: a close that stopped at its first failure once
left the bot connected with part of it closed, and ``;meta kill`` waiting for
good. Standard library only, so that both TLE and KCPC's services use it.
"""

import asyncio
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import NoReturn

# The time a step has, unless it says otherwise. Read as each step runs.
STEP_TIME_LIMIT = 5.0

# Steps that ran out of time: cancelled, but maybe not ended yet. The event
# loop keeps only a weak reference to a task.
_abandoned: set['asyncio.Future[object]'] = set()


@dataclass(frozen=True)
class Step:
    """One step of a shutdown.

    ``run`` returns False if the step ran but failed, having logged why itself;
    anything else, or nothing, is success. ``time_limit`` is in seconds: None
    for STEP_TIME_LIMIT.
    """

    description: str
    run: Callable[[], Awaitable[object]]
    time_limit: float | None = None


def time_limit_of(steps: Iterable[Step]) -> float:
    """The longest ``run_steps`` can take over ``steps``: the sum of their time
    limits, with STEP_TIME_LIMIT as it is now for those without one.

    A step that runs ``run_steps`` itself needs more than this, with room to
    spare, or its last step can be cut short: each step takes a little longer
    than its limit.
    """
    return sum(
        STEP_TIME_LIMIT if step.time_limit is None else step.time_limit
        for step in steps
    )


async def run_steps(
    steps: Iterable[Step], *, logger: logging.Logger, what: str
) -> bool:
    """Run each step in turn, each within its time limit; whether every one
    finished.

    A step that raises is logged as '<what>: could not <description>' with
    its traceback; one that runs out of time is cancelled, left to end on its
    own, and logged as '<what>: could not <description> within N seconds'.
    Either way the next step runs. Cancelling the caller cancels the step
    running, and the steps after it don't run.
    """
    clean = True
    for step in steps:
        if not await _run_step(step, logger=logger, what=what):
            clean = False
    return clean


async def _run_step(step: Step, *, logger: logging.Logger, what: str) -> bool:
    limit = STEP_TIME_LIMIT if step.time_limit is None else step.time_limit
    try:
        running = asyncio.ensure_future(step.run())
    except Exception:
        logger.error('%s: could not %s', what, step.description, exc_info=True)
        return False
    try:
        # Not asyncio.wait_for, which, on every Python version, waits for a
        # step that ignores its cancellation.
        done, _ = await asyncio.wait({running}, timeout=limit)
    except asyncio.CancelledError:
        # Cancelled from outside, such as by the time limit of a step that ran
        # these steps: the step is cut short, and not kept to end on its own.
        running.cancel()
        raise
    if not done:
        running.cancel()
        _abandoned.add(running)
        running.add_done_callback(_let_go)
        logger.error(
            '%s: could not %s within %g seconds', what, step.description, limit
        )
        return False
    if running.cancelled():
        logger.error('%s: could not %s: it was cancelled', what, step.description)
        return False
    error = running.exception()
    if error is not None:
        logger.error('%s: could not %s', what, step.description, exc_info=error)
        return False
    return running.result() is not False


def _let_go(step: 'asyncio.Future[object]') -> None:
    _abandoned.discard(step)
    if not step.cancelled():
        # Retrieved, so that asyncio doesn't report it as never retrieved: the
        # step was logged as out of time already.
        step.exception()


def hard_exit(code: int) -> NoReturn:
    """Flush the logs and end the process now, whatever is still open.

    For a close that failed: a database left open keeps its thread, and with
    it the process, alive.
    """
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)
