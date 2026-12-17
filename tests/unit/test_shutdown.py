"""Tests for tle.util.shutdown: steps that run each within a time limit, and
whose failures stop none of the others.
"""

import asyncio
import io
import logging
from collections.abc import Callable

import pytest

from tle.util import shutdown
from tle.util.shutdown import Step, run_steps

LOGGER = logging.getLogger('test.shutdown')


def recorded(name: str, steps: list[str]) -> Callable[[], object]:
    async def run() -> None:
        steps.append(name)

    return run


async def hang() -> None:
    await asyncio.Event().wait()


def errors(caplog: pytest.LogCaptureFixture) -> list[tuple[str, bool]]:
    """Each error logged: its text, and whether it has a traceback."""
    return [
        (record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


async def test_the_steps_run_in_order() -> None:
    ran: list[str] = []

    clean = await run_steps(
        [Step(name, recorded(name, ran)) for name in ('a', 'b', 'c')],
        logger=LOGGER,
        what='Test',
    )

    assert clean
    assert ran == ['a', 'b', 'c']


async def test_a_step_that_fails_is_logged_and_the_rest_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran: list[str] = []

    async def fail() -> None:
        raise RuntimeError('database is locked')

    clean = await run_steps(
        [
            Step('do a', recorded('a', ran)),
            Step('do b', fail),
            Step('do c', recorded('c', ran)),
        ],
        logger=LOGGER,
        what='Test',
    )

    assert not clean
    assert ran == ['a', 'c']
    assert errors(caplog) == [('Test: could not do b', True)]


async def test_a_step_that_hangs_is_cut_short_and_the_rest_still_run(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran: list[str] = []

    clean = await asyncio.wait_for(
        run_steps(
            [Step('do a', hang, 0.05), Step('do b', recorded('b', ran))],
            logger=LOGGER,
            what='Test',
        ),
        5,
    )

    assert not clean
    assert ran == ['b']
    assert errors(caplog) == [('Test: could not do a within 0.05 seconds', False)]


async def test_a_step_that_ignores_its_cancellation_holds_nothing_up() -> None:
    # asyncio.wait_for, on every Python version, waits for such a step to end.
    ran: list[str] = []
    stubborn = asyncio.Event()

    async def ignore_cancellation() -> None:
        while not stubborn.is_set():
            try:
                await stubborn.wait()
            except asyncio.CancelledError:
                pass

    try:
        clean = await asyncio.wait_for(
            run_steps(
                [
                    Step('do a', ignore_cancellation, 0.05),
                    Step('do b', recorded('b', ran)),
                ],
                logger=LOGGER,
                what='Test',
            ),
            5,
        )
    finally:
        stubborn.set()

    assert not clean
    assert ran == ['b']


async def test_a_step_that_says_it_failed_is_not_logged_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # As KCPC's shutdown, which logs its own failures.
    async def failed() -> bool:
        return False

    clean = await run_steps([Step('do a', failed)], logger=LOGGER, what='Test')

    assert not clean
    assert errors(caplog) == []


async def test_a_step_that_cannot_even_start_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> None:
        raise TypeError('not a coroutine')

    clean = await run_steps(
        [Step('do a', broken)],  # type: ignore[arg-type]
        logger=LOGGER,
        what='Test',
    )

    assert not clean
    assert errors(caplog) == [('Test: could not do a', True)]


async def test_the_default_time_limit_is_read_as_each_step_runs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(shutdown, 'STEP_TIME_LIMIT', 0.05)

    clean = await asyncio.wait_for(
        run_steps([Step('do a', hang)], logger=LOGGER, what='Test'), 5
    )

    assert not clean
    assert errors(caplog) == [('Test: could not do a within 0.05 seconds', False)]


def test_the_time_limit_of_steps_is_the_sum_of_theirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps = [Step('a', hang), Step('b', hang, 2.5), Step('c', hang)]
    assert shutdown.time_limit_of(steps) == 12.5
    assert shutdown.time_limit_of([]) == 0

    # The default as it is now.
    monkeypatch.setattr(shutdown, 'STEP_TIME_LIMIT', 1.0)
    assert shutdown.time_limit_of(steps) == 4.5


async def test_a_step_cut_short_is_kept_until_it_ends() -> None:
    # The event loop keeps only a weak reference to a task.
    started = asyncio.Event()

    async def slow() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            for _ in range(3):
                await asyncio.sleep(0)

    await run_steps([Step('do a', slow, 0.05)], logger=LOGGER, what='Test')

    assert len(shutdown._abandoned) == 1
    for _ in range(100):
        if not shutdown._abandoned:
            break
        await asyncio.sleep(0)
    assert shutdown._abandoned == set()


async def test_a_cancelled_caller_cancels_the_step_running() -> None:
    started = asyncio.Event()
    step_cancelled = asyncio.Event()

    async def step() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            step_cancelled.set()
            raise

    closing = asyncio.create_task(
        run_steps([Step('do a', step, 3600)], logger=LOGGER, what='Test')
    )
    await asyncio.wait_for(started.wait(), 5)
    closing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await closing
    await asyncio.wait_for(step_cancelled.wait(), 5)


def test_hard_exit_flushes_the_logs_then_ends_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.flush = lambda: order.append('flushed')  # type: ignore[method-assign]
    logging.getLogger().addHandler(handler)

    def exit_now(code: int) -> None:
        order.append(f'exit {code}')
        raise SystemExit(code)

    monkeypatch.setattr(shutdown.os, '_exit', exit_now)
    try:
        with pytest.raises(SystemExit):
            shutdown.hard_exit(1)
    finally:
        logging.getLogger().removeHandler(handler)

    assert order[-2:] == ['flushed', 'exit 1']
