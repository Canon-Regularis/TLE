"""Tests for tle.util.tasks.

Waiter, ExceptionHandler, Task, TaskSpec, decorators, and what a task logs
when it fails.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from discord.ext import commands

# Imported before tle.util.tasks, which can't be imported first: its import of
# codeforces_common loads the caches, which import tasks back.
import tle.util.codeforces_common  # noqa: F401
from tle.kcpc.core.errors import MAX_ERROR_LENGTH, describe_error
from tle.util import codeforces_api as cf, tasks as tle_tasks
from tle.util.events import ContestListRefresh, EventSystem
from tle.util.tasks import (
    ExceptionHandler,
    Task,
    TaskAlreadyRunning,
    TaskPhase,
    TaskSpec,
    Waiter,
    WaiterRequired,
    task,
    task_spec,
)

# --- Waiter ---


class TestWaiter:
    def test_fixed_delay_creation(self):
        w = Waiter.fixed_delay(5.0)
        assert w.run_first is False
        assert w.needs_instance is False

    def test_fixed_delay_run_first(self):
        w = Waiter.fixed_delay(5.0, run_first=True)
        assert w.run_first is True

    async def test_fixed_delay_wait_returns_delay(self):
        w = Waiter.fixed_delay(0.01)
        result = await w.wait()
        assert result == 0.01

    @patch('tle.util.tasks.cf_common')
    def test_for_event_creation(self, mock_cf_common):
        w = Waiter.for_event(ContestListRefresh)
        assert w.run_first is True
        assert w.needs_instance is False

    @patch('tle.util.tasks.cf_common')
    async def test_for_event_waits_for_the_next_event_it_kept(self, mock_cf_common):
        mock_cf_common.event_sys = EventSystem()
        w = Waiter.for_event(ContestListRefresh)
        subscription = w.open()
        first, second = ContestListRefresh([1]), ContestListRefresh([2])
        mock_cf_common.event_sys.dispatch(ContestListRefresh, [1])
        mock_cf_common.event_sys.dispatch(ContestListRefresh, [2])

        assert (await w.wait(None, subscription)).contests == first.contests
        assert (await w.wait(None, subscription)).contests == second.contests

    def test_requires_coroutine(self):
        def sync_func():
            pass

        with pytest.raises(TypeError, match='coroutine'):
            Waiter(sync_func)

    async def test_wait_with_instance(self):
        results = []

        async def wait_func(instance):
            results.append(instance)
            return 'done'

        w = Waiter(wait_func, needs_instance=True)
        result = await w.wait(instance='my_instance')
        assert result == 'done'
        assert results == ['my_instance']


# --- ExceptionHandler ---


class TestExceptionHandler:
    def test_requires_coroutine(self):
        def sync_func(ex):
            pass

        with pytest.raises(TypeError, match='coroutine'):
            ExceptionHandler(sync_func)

    async def test_handle_calls_func(self):
        handled = []

        async def handler(ex):
            handled.append(ex)

        eh = ExceptionHandler(handler)
        err = ValueError('test')
        await eh.handle(err)
        assert handled == [err]

    async def test_handle_with_instance(self):
        handled = []

        async def handler(instance, ex):
            handled.append((instance, ex))

        eh = ExceptionHandler(handler, needs_instance=True)
        err = ValueError('test')
        await eh.handle(err, instance='obj')
        assert handled == [('obj', err)]


# --- Task ---


class TestTask:
    def test_requires_coroutine(self):
        def sync_func(arg):
            pass

        with pytest.raises(TypeError, match='coroutine'):
            Task('test', sync_func, None)

    def test_not_running_initially(self):
        async def func(arg):
            pass

        t = Task('test', func, None)
        assert t.running is False

    def test_start_without_waiter_raises(self):
        async def func(arg):
            pass

        t = Task('test', func, None)
        with pytest.raises(WaiterRequired):
            t.start()

    async def test_start_and_stop_lifecycle(self):
        call_count = 0

        async def func(arg):
            nonlocal call_count
            call_count += 1

        w = Waiter.fixed_delay(0.01)
        t = Task('test', func, w)
        try:
            t.start()
            assert t.running is True
            await asyncio.sleep(0.05)
            assert call_count >= 1
        finally:
            await t.stop()
        # After stop, wait for cancellation to propagate
        await asyncio.sleep(0.01)
        assert t.running is False

    async def test_start_already_running_raises(self):
        async def func(arg):
            pass

        w = Waiter.fixed_delay(0.1)
        t = Task('test', func, w)
        try:
            t.start()
            with pytest.raises(TaskAlreadyRunning):
                t.start()
        finally:
            await t.stop()

    async def test_manual_trigger_with_arg(self):
        received = []

        async def func(arg):
            received.append(arg)

        t = Task('test', func, None)
        await t.manual_trigger(arg='hello')
        assert received == ['hello']

    async def test_manual_trigger_none_default(self):
        received = []

        async def func(arg):
            received.append(arg)

        t = Task('test', func, None)
        await t.manual_trigger()
        assert received == [None]

    async def test_exception_handler_called_on_error(self):
        errors = []

        async def func(arg):
            raise ValueError('boom')

        async def handle_ex(ex):
            errors.append(str(ex))

        eh = ExceptionHandler(handle_ex)
        t = Task('test', func, None, exception_handler=eh)
        await t.manual_trigger()
        assert errors == ['boom']

    async def test_func_called_with_instance(self):
        received = []

        async def func(self, arg):
            received.append((self, arg))

        t = Task('test', func, None, instance='my_obj')
        await t.manual_trigger(arg='data')
        assert received == [('my_obj', 'data')]

    async def test_waiter_run_first_ordering(self):
        order = []

        async def func(arg):
            order.append(f'func:{arg}')

        w = Waiter.fixed_delay(0.01, run_first=True)
        t = Task('test', func, w)
        try:
            t.start()
            await asyncio.sleep(0.05)
            # With run_first=True, the waiter runs before the first func call
            # so first func call receives the waiter result (0.01)
            assert len(order) >= 1
            assert order[0] == 'func:0.01'
        finally:
            await t.stop()

    def test_waiter_decorator(self):
        async def func(arg):
            pass

        t = Task('test', func, None)

        @t.waiter()
        async def my_waiter():
            return 42

        assert t._waiter is not None
        assert isinstance(t._waiter, Waiter)

    def test_exception_handler_decorator(self):
        async def func(arg):
            pass

        t = Task('test', func, None)

        @t.exception_handler()
        async def my_handler(ex):
            pass

        assert t._exception_handler is not None
        assert isinstance(t._exception_handler, ExceptionHandler)

    async def test_running_false_after_stop(self):
        async def func(arg):
            pass

        w = Waiter.fixed_delay(0.1)
        t = Task('test', func, w)
        try:
            t.start()
            assert t.running is True
        finally:
            await t.stop()
        await asyncio.sleep(0.01)
        assert t.running is False


# --- Errors in a task ---


def logged(caplog):
    """Each captured record's level and message."""
    return [(record.levelno, record.getMessage()) for record in caplog.records]


def failing_task(error, handled):
    """A task named as the contest list's, whose runs raise `error`; its
    exception handler collects what it is given in `handled`.
    """

    async def func(arg):
        raise error

    async def handle(ex):
        handled.append(ex)

    return Task('ContestCacheUpdate', func, None, ExceptionHandler(handle))


class TestTaskErrors:
    async def test_a_long_error_is_kept_to_500_characters(self):
        t = failing_task(ValueError('x' * 1000), [])

        await t.manual_trigger()

        text = t.status().last_error
        assert text == 'ValueError: ' + 'x' * 487 + '\N{HORIZONTAL ELLIPSIS}'
        assert len(text) == MAX_ERROR_LENGTH

    @pytest.mark.parametrize(
        'make_error',
        [
            # Any Codeforces error, whatever the client made of the answer.
            pytest.param(cf.CodeforcesApiError, id='any'),
            # No useful answer, after the client's tries: Codeforces down, an
            # error page or a timeout.
            pytest.param(cf.ClientError, id='no-answer'),
            pytest.param(
                lambda: cf.CallLimitExceededError('Call limit exceeded'),
                id='call-limit',
            ),
            # A refusal; the client warns about it itself if it doesn't
            # expect it.
            pytest.param(
                lambda: cf.TrueApiError(
                    'contestId: Non-gym contest standings for non-admin users are'
                    ' available only via anonymous GET requests with no extra'
                    ' parameters'
                ),
                id='refused',
            ),
        ],
    )
    async def test_a_codeforces_error_is_information_without_a_traceback(
        self, make_error, caplog
    ):
        error = make_error()
        handled = []
        t = failing_task(error, handled)

        with caplog.at_level(logging.INFO, logger='Task'):
            await t.manual_trigger()

        assert logged(caplog) == [
            (logging.INFO, 'Manually triggering task `ContestCacheUpdate`.'),
            (
                logging.INFO,
                'Task `ContestCacheUpdate` stopped on a Codeforces error,'
                f' ignoring: {error!r}',
            ),
        ]
        assert all(record.exc_info is None for record in caplog.records)
        # Still reported: the contest list, for one, then retries sooner.
        assert handled == [error]

    @pytest.mark.parametrize(
        'make_error',
        [
            pytest.param(lambda: ValueError('boom'), id='bug'),
            pytest.param(lambda: KeyError('result'), id='missing-key'),
            # A command error, but not a Codeforces one.
            pytest.param(
                lambda: commands.CommandError('No channel for rated virtual contests'),
                id='other-command-error',
            ),
        ],
    )
    async def test_any_other_error_is_a_warning_with_its_traceback(
        self, make_error, caplog
    ):
        error = make_error()
        handled = []
        t = failing_task(error, handled)

        with caplog.at_level(logging.INFO, logger='Task'):
            await t.manual_trigger()

        assert logged(caplog) == [
            (logging.INFO, 'Manually triggering task `ContestCacheUpdate`.'),
            (logging.WARNING, 'Exception in task `ContestCacheUpdate`, ignoring.'),
        ]
        assert caplog.records[-1].exc_info[1] is error
        assert handled == [error]

    async def test_the_task_runs_again_after_a_codeforces_error(self, caplog):
        error = cf.ClientError()
        # The waiter hands each run its argument when the test says so, so
        # nothing waits on the clock.
        turns = asyncio.Queue()
        runs = asyncio.Queue()

        async def func(arg):
            await runs.put(arg)
            if arg == 'down':
                raise error

        async def wait():
            return await turns.get()

        t = Task('ContestCacheUpdate', func, Waiter(wait, run_first=True))
        with caplog.at_level(logging.INFO, logger='Task'):
            t.start()
            try:
                for arg in ('down', 'up'):
                    await turns.put(arg)
                    # Bounded, so that a task that died fails the test instead
                    # of hanging it.
                    assert await asyncio.wait_for(runs.get(), 5) == arg
                assert t.running is True
            finally:
                await t.stop()

        assert logged(caplog) == [
            (logging.INFO, 'Starting up task `ContestCacheUpdate`.'),
            (
                logging.INFO,
                'Task `ContestCacheUpdate` stopped on a Codeforces error,'
                f' ignoring: {error!r}',
            ),
            (logging.INFO, 'Stopping task `ContestCacheUpdate`.'),
        ]


# --- TaskSpec ---


class TestTaskSpec:
    def test_requires_coroutine(self):
        def sync_func(self, arg):
            pass

        with pytest.raises(TypeError, match='coroutine'):
            TaskSpec('test', sync_func)

    def test_descriptor_returns_self_from_class(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func)

        class MyClass:
            my_task = spec

        assert MyClass.my_task is spec

    def test_creates_task_from_instance(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func, waiter=Waiter.fixed_delay(1.0))

        class MyClass:
            my_task = spec

        obj = MyClass()
        result = obj.my_task
        assert isinstance(result, Task)
        assert result.name == 'test'
        assert result.instance is obj

    def test_caches_per_instance(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func)

        class MyClass:
            my_task = spec

        obj = MyClass()
        assert obj.my_task is obj.my_task

    def test_different_instances_get_different_tasks(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func)

        class MyClass:
            my_task = spec

        a = MyClass()
        b = MyClass()
        assert a.my_task is not b.my_task

    def test_waiter_decorator(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func)

        @spec.waiter()
        async def my_waiter(self):
            return 42

        assert spec._waiter is not None

    def test_exception_handler_decorator(self):
        async def func(self, arg):
            pass

        spec = TaskSpec('test', func)

        @spec.exception_handler()
        async def my_handler(self, ex):
            pass

        assert spec._exception_handler is not None


# --- Decorators ---


class TestDecorators:
    def test_task_creates_task(self):
        @task(name='test', waiter=Waiter.fixed_delay(1.0))
        async def my_task(arg):
            pass

        assert isinstance(my_task, Task)
        assert my_task.name == 'test'
        assert my_task.instance is None

    def test_task_spec_creates_task_spec(self):
        @task_spec(name='test')
        async def my_task(self, arg):
            pass

        assert isinstance(my_task, TaskSpec)
        assert my_task.name == 'test'


# --- Tasks that wait for events ---


class TestTasksThatWaitForEvents:
    """A task waiting with Waiter.for_event keeps each event sent from the
    moment it starts: one sent while it runs, or before it first waits, runs
    it again rather than being missed.
    """

    @staticmethod
    def task(event_sys, runs, release=None):
        async def func(event):
            await runs.put(event.contests)
            if release is not None:
                await release.wait()

        with patch('tle.util.tasks.cf_common') as mock_cf_common:
            mock_cf_common.event_sys = event_sys
            waiter = Waiter.for_event(ContestListRefresh)
            t = Task('ContestCogUpdate', func, waiter)
            t.start()
        return t

    async def test_an_event_sent_before_its_first_wait_is_kept(self):
        es = EventSystem()
        runs = asyncio.Queue()
        t = self.task(es, runs)
        try:
            # Sent at once: the task has not started waiting yet.
            es.dispatch(ContestListRefresh, [1])
            assert await asyncio.wait_for(runs.get(), 5) == [1]
        finally:
            await t.stop()

    async def test_an_event_sent_while_it_runs_runs_it_again(self):
        es = EventSystem()
        runs = asyncio.Queue()
        release = asyncio.Event()
        t = self.task(es, runs, release)
        try:
            es.dispatch(ContestListRefresh, [1])
            assert await asyncio.wait_for(runs.get(), 5) == [1]
            # Still running the first: no one-off wait is open now.
            es.dispatch(ContestListRefresh, [2])
            release.set()
            assert await asyncio.wait_for(runs.get(), 5) == [2]
        finally:
            await t.stop()

    async def test_a_stopped_task_keeps_nothing(self):
        es = EventSystem()
        t = self.task(es, asyncio.Queue())

        await t.stop()

        assert es.subscriptions_by_event[ContestListRefresh] == []

    async def test_a_restarted_task_keeps_one_subscription(self):
        es = EventSystem()
        t = self.task(es, asyncio.Queue())
        await t.stop()
        with patch('tle.util.tasks.cf_common') as mock_cf_common:
            mock_cf_common.event_sys = es
            t.start()
        try:
            assert len(es.subscriptions_by_event[ContestListRefresh]) == 1
        finally:
            await t.stop()


# --- Supervision: retried waits, waiting stops, and the status of each task ---


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def now(monkeypatch):
    monkeypatch.setattr(tle_tasks, '_now', lambda: NOW)
    return NOW


@pytest.fixture
def pauses(monkeypatch):
    """The pauses after failed waits, in seconds; each ends at once."""
    paused = []

    async def pause(seconds):
        paused.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(tle_tasks, '_pause', pause)
    return paused


async def until(condition):
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError('never happened')


async def noop(arg):
    pass


class Boom(BaseException):
    """An error no handler catches: it ends a task."""


def waiter_failing(outcomes):
    """A waiter that runs first, and whose waits go as ``outcomes`` says, in
    turn: an exception to raise, or None to end. Once they are used up it
    waits for good.
    """
    outcomes = list(outcomes)

    async def wait():
        if not outcomes:
            await asyncio.Event().wait()
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    return Waiter(wait, run_first=True)


class TestRetriedWaits:
    async def test_a_failed_wait_is_tried_again_after_a_pause_that_doubles(
        self, pauses
    ):
        # Once, a wait that failed ended the task, with nothing logged.
        runs = []

        async def func(arg):
            runs.append(arg)

        t = Task('Waits', func, waiter_failing([OSError('down')] * 7))
        t.start()
        try:
            await until(lambda: len(pauses) == 7)
        finally:
            await t.stop()

        # From a minute, doubling, at most half an hour.
        assert pauses == [60, 120, 240, 480, 960, 1800, 1800]
        assert runs == []

    async def test_a_wait_that_succeeds_starts_the_pauses_again(self, pauses):
        runs = []

        async def func(arg):
            runs.append(arg)

        failure = OSError('down')
        outcomes = [failure, failure, None, failure, failure]
        t = Task('Waits', func, waiter_failing(outcomes))
        t.start()
        try:
            await until(lambda: len(pauses) == 4)
        finally:
            await t.stop()

        assert pauses == [60, 120, 60, 120]
        assert len(runs) == 1

    async def test_the_first_failure_is_a_warning_and_the_rest_information(
        self, pauses, caplog
    ):
        async def func(arg):
            pass

        t = Task('Waits', func, waiter_failing([OSError('a'), OSError('b'), None]))
        with caplog.at_level(logging.INFO, logger='Task'):
            t.start()
            try:
                await until(lambda: 'waits again, after' in caplog.text)
            finally:
                await t.stop()

        failures = [
            (record.levelno, record.getMessage(), record.exc_info is not None)
            for record in caplog.records
            if 'could not wait' in record.getMessage()
            or 'waits again' in record.getMessage()
        ]
        assert failures == [
            (
                logging.WARNING,
                'Task `Waits` could not wait for its next run; it waits again in 1 '
                'minute.',
                True,
            ),
            (
                logging.INFO,
                'Task `Waits` could not wait for its next run; it waits again in 2 '
                'minutes.',
                True,
            ),
            (logging.INFO, 'Task `Waits` waits again, after 2 failed waits.', False),
        ]

    async def test_while_it_pauses_its_status_says_when_it_waits_again(
        self, monkeypatch, now
    ):
        paused = asyncio.Event()
        resume = asyncio.Event()

        async def pause(seconds):
            paused.set()
            await resume.wait()

        monkeypatch.setattr(tle_tasks, '_pause', pause)

        async def func(arg):
            pass

        t = Task('Waits', func, waiter_failing([OSError('down')]))
        t.start()
        try:
            await asyncio.wait_for(paused.wait(), 5)
            status = t.status()
        finally:
            await t.stop()

        assert status.phase is TaskPhase.RETRYING
        assert status.next_run == now + timedelta(seconds=60)
        assert (status.failures, status.last_error) == (1, 'OSError: down')


class TestExceptionHandlers:
    async def test_a_handler_that_fails_is_logged_and_the_task_goes_on(self, caplog):
        runs = asyncio.Queue()
        turns = asyncio.Queue()

        async def func(arg):
            await runs.put(arg)
            raise ValueError('run failed')

        async def handle(ex):
            raise RuntimeError('handler failed')

        async def wait():
            return await turns.get()

        t = Task(
            'Handled', func, Waiter(wait, run_first=True), ExceptionHandler(handle)
        )
        t.start()
        try:
            await turns.put(1)
            assert await asyncio.wait_for(runs.get(), 5) == 1
            await turns.put(2)
            # Once, the handler's error ended the task.
            assert await asyncio.wait_for(runs.get(), 5) == 2
        finally:
            await t.stop()

        handler_failures = [
            record
            for record in caplog.records
            if record.getMessage()
            == 'The exception handler of task `Handled` failed, ignoring.'
        ]
        assert len(handler_failures) == 2
        assert all(record.levelno == logging.WARNING for record in handler_failures)
        assert all(record.exc_info is not None for record in handler_failures)


class TestStopping:
    @staticmethod
    def slow_to_end(name, started):
        """A task whose run takes a few turns of the event loop to end once
        cancelled, as one closing a connection does.
        """

        async def func(arg):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                for _ in range(5):
                    await asyncio.sleep(0)

        return Task(name, func, Waiter.fixed_delay(3600, run_first=False))

    async def test_stop_returns_once_the_task_has_ended(self):
        started = asyncio.Event()
        t = self.slow_to_end('Slow', started)
        t.start()
        await asyncio.wait_for(started.wait(), 5)

        await t.stop()

        assert not t.running
        assert t.asyncio_task.done()

    async def test_a_task_stopped_by_another_starts_again_at_once(self):
        # As the ranklist cache stops and starts its monitor from its update
        # task: once, the monitor was still ending, and start() refused.
        started = asyncio.Event()
        t = self.slow_to_end('Monitor', started)
        t.start()
        await asyncio.wait_for(started.wait(), 5)

        async def restart():
            await t.stop()
            t.start()

        await asyncio.wait_for(asyncio.create_task(restart()), 5)

        assert t.running
        await t.stop()

    async def test_a_task_that_stops_itself_ends_quietly(self, caplog):
        # As the monitors do once nothing is left to monitor.
        ran = asyncio.Event()
        t = None

        async def func(arg):
            ran.set()
            await t.stop()

        t = Task('Monitor', func, Waiter.fixed_delay(3600))
        with caplog.at_level(logging.INFO, logger='Task'):
            t.start()
            await asyncio.wait_for(ran.wait(), 5)
            await until(lambda: not t.running)
            # Its done callback runs a turn after it ends.
            await asyncio.sleep(0)
            await asyncio.sleep(0)

        assert t.status().phase is TaskPhase.STOPPED
        assert 'unexpectedly' not in caplog.text
        assert 'without being stopped' not in caplog.text

    @staticmethod
    def once(error):
        """``error`` the first time, so that a task that swallowed it can still
        be cancelled at the end of a failing test."""
        errors = [error]

        def raise_it():
            if errors:
                raise errors.pop()

        return raise_it

    @staticmethod
    async def stop_quickly(t, started):
        t.start()
        await asyncio.wait_for(started.wait(), 5)
        # Once, an error raised as it stopped swallowed the cancellation, and
        # stop() waited for ever.
        await asyncio.wait_for(t.stop(), 5)

    @staticmethod
    def failed_as_it_stopped(caplog, name):
        return [
            (record.levelno, record.exc_info[1])
            for record in caplog.records
            if record.getMessage() == f'Task `{name}` failed as it stopped.'
        ]

    @pytest.mark.parametrize('error', [RuntimeError('close failed'), Boom('close')])
    async def test_a_run_that_fails_as_it_stops_ends_and_is_logged(self, caplog, error):
        started = asyncio.Event()
        fail = self.once(error)

        async def func(arg):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                fail()

        t = Task('Closing', func, Waiter.fixed_delay(3600, run_first=False))
        await self.stop_quickly(t, started)

        assert not t.running
        assert self.failed_as_it_stopped(caplog, 'Closing') == [(logging.ERROR, error)]
        assert 'Exception in task' not in caplog.text
        status = t.status()
        assert status.phase is TaskPhase.STOPPED
        assert (status.failures, status.last_error) == (
            1,
            describe_error(error, limit=MAX_ERROR_LENGTH),
        )

    async def test_a_wait_that_fails_as_it_stops_ends_and_is_logged(
        self, caplog, pauses
    ):
        started = asyncio.Event()
        error = RuntimeError('unsubscribe failed')
        fail = self.once(error)

        async def wait():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                fail()

        t = Task('Waiting', noop, Waiter(wait, run_first=True))
        await self.stop_quickly(t, started)

        assert not t.running
        assert self.failed_as_it_stopped(caplog, 'Waiting') == [(logging.ERROR, error)]
        assert 'could not wait' not in caplog.text
        assert pauses == []

    async def test_a_handler_that_fails_as_it_stops_ends_and_is_logged(self, caplog):
        started = asyncio.Event()
        error = RuntimeError('report failed')
        fail = self.once(error)

        async def func(arg):
            raise ValueError('run failed')

        async def handle(ex):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                fail()

        t = Task(
            'Handled',
            func,
            Waiter.fixed_delay(3600, run_first=False),
            ExceptionHandler(handle),
        )
        await self.stop_quickly(t, started)

        assert not t.running
        assert self.failed_as_it_stopped(caplog, 'Handled') == [(logging.ERROR, error)]
        assert 'exception handler' not in caplog.text

    async def test_an_error_in_a_manual_run_is_still_ignored_while_it_stops(
        self, caplog
    ):
        # A manual run is another task's: stopping this one doesn't end it,
        # even while the stop is still waiting for the task's cleanup.
        started = asyncio.Event()
        cleaning_up = asyncio.Event()
        cleaned_up = asyncio.Event()
        manual = asyncio.Event()

        async def func(arg):
            if arg == 'manual':
                await manual.wait()
                raise ValueError('manual run failed')
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning_up.set()
                await cleaned_up.wait()

        t = Task('Manual', func, Waiter.fixed_delay(3600, run_first=False))
        t.start()
        await asyncio.wait_for(started.wait(), 5)
        trigger = asyncio.create_task(t.manual_trigger('manual'))
        stopping = asyncio.create_task(t.stop())
        await asyncio.wait_for(cleaning_up.wait(), 5)
        manual.set()
        await asyncio.wait_for(trigger, 5)
        assert not stopping.done()
        cleaned_up.set()
        await asyncio.wait_for(stopping, 5)

        assert 'Exception in task `Manual`, ignoring.' in caplog.text
        assert self.failed_as_it_stopped(caplog, 'Manual') == []


class TestUnexpectedEnds:
    async def test_a_task_that_ends_by_an_error_is_logged_and_its_status_says_so(
        self, caplog
    ):
        t = Task('Doomed', noop, waiter_failing([Boom('gone')]))
        t.start()
        # Its done callback runs a turn after it ends.
        await until(lambda: t.status().phase is TaskPhase.ENDED)

        [record] = [r for r in caplog.records if 'unexpectedly' in r.getMessage()]
        assert (record.levelno, record.getMessage()) == (
            logging.ERROR,
            'Task `Doomed` ended unexpectedly.',
        )
        assert record.exc_info[0] is Boom
        status = t.status()
        assert status.phase is TaskPhase.ENDED
        assert (status.failures, status.last_error) == (1, 'Boom: gone')

    async def test_a_task_cancelled_without_stop_is_information(self, caplog):
        # As the event loop closes, say.
        t = Task('Cancelled', noop, Waiter.fixed_delay(3600))
        with caplog.at_level(logging.INFO, logger='Task'):
            t.start()
            await asyncio.sleep(0)
            t.asyncio_task.cancel()
            await until(lambda: t.status().phase is TaskPhase.ENDED)

        assert (
            logging.INFO,
            'Task `Cancelled` was cancelled without being stopped.',
        ) in logged(caplog)
        assert t.status().phase is TaskPhase.ENDED

    async def test_one_that_ended_starts_again_with_one_subscription(self):
        es = EventSystem()
        with patch('tle.util.tasks.cf_common') as mock_cf_common:
            mock_cf_common.event_sys = es
            t = Task('Ending', noop, Waiter.for_event(ContestListRefresh))
            t.start()
            await asyncio.sleep(0)
            # Ended without stop(): its subscription stayed open.
            t.asyncio_task.cancel()
            await until(lambda: not t.running)
            t.start()
        try:
            assert len(es.subscriptions_by_event[ContestListRefresh]) == 1
        finally:
            await t.stop()
        assert es.subscriptions_by_event[ContestListRefresh] == []


class TestStatus:
    async def test_the_statuses_are_of_the_tasks_started_here_by_name(self):
        tasks = [Task(name, noop, Waiter.fixed_delay(3600)) for name in 'BAC']
        tasks[0].start()
        tasks[1].start()
        await tasks[1].stop()
        # Started on another event loop, as in another test.
        other_loop = asyncio.new_event_loop()
        try:
            tasks[2]._loop = other_loop
            tle_tasks._started.add(tasks[2])

            listed = [(s.name, s.phase) for s in tle_tasks.statuses()]
        finally:
            other_loop.close()
            await tasks[0].stop()

        assert listed == [('A', TaskPhase.STOPPED), ('B', TaskPhase.WAITING)]

    async def test_the_statuses_are_in_order_of_name(self, monkeypatch):
        tasks = [Task(name, noop, Waiter.fixed_delay(3600)) for name in 'CAB']
        monkeypatch.setattr(tle_tasks, '_here', lambda: tasks)

        assert [s.name for s in tle_tasks.statuses()] == ['A', 'B', 'C']

    async def test_a_task_never_started_is_not_listed(self):
        idle = Task('Idle', noop, Waiter.fixed_delay(3600))
        started = Task('Started', noop, Waiter.fixed_delay(3600))
        started.start()
        try:
            listed = [status.name for status in tle_tasks.statuses()]
        finally:
            await started.stop()

        assert listed == ['Started']
        assert idle.status().phase is TaskPhase.STOPPED  # kept until here

    async def test_a_fixed_delay_tells_the_next_run(self, now):
        t = Task('Timed', noop, Waiter.fixed_delay(90))
        t.start()
        try:
            # After its first run.
            await until(lambda: t.status().next_run is not None)
            status = t.status()
        finally:
            await t.stop()

        assert status.next_run == now + timedelta(seconds=90)
        assert status.waits_for is None

    async def test_an_event_waiter_tells_the_event(self):
        es = EventSystem()
        with patch('tle.util.tasks.cf_common') as mock_cf_common:
            mock_cf_common.event_sys = es
            t = Task('Evented', noop, Waiter.for_event(ContestListRefresh))
            t.start()
        try:
            await until(lambda: t.status().phase is TaskPhase.WAITING)
            status = t.status()
        finally:
            await t.stop()

        assert (status.next_run, status.waits_for) == (None, 'ContestListRefresh')

    async def test_a_waiter_s_delay_can_come_from_its_instance(self, now):
        class Cache:
            next_delay = 300

            @task_spec(name='CacheUpdate')
            async def update(self, _):
                pass

            @update.waiter(delay=lambda cache: cache.next_delay)
            async def wait(self):
                await asyncio.Event().wait()

        cache = Cache()
        cache.update.start()
        try:
            await until(lambda: cache.update.status().next_run is not None)
            first = cache.update.status().next_run
        finally:
            await cache.update.stop()

        assert first == now + timedelta(seconds=300)

    async def test_a_run_s_outcome_is_kept_until_one_succeeds(self, now):
        outcomes = [ValueError('boom'), None]

        async def func(arg):
            outcome = outcomes.pop(0)
            if outcome is not None:
                raise outcome

        t = Task('Kept', func, Waiter.fixed_delay(3600))
        await t.manual_trigger()
        failed = t.status()
        await t.manual_trigger()
        succeeded = t.status()

        assert (failed.failures, failed.last_error, failed.last_run) == (
            1,
            'ValueError: boom',
            now,
        )
        assert (succeeded.failures, succeeded.last_error) == (0, None)

    async def test_a_run_going_on_is_running(self, now):
        release = asyncio.Event()

        async def func(arg):
            await release.wait()

        t = Task('Busy', func, Waiter.fixed_delay(3600))
        run = asyncio.create_task(t.manual_trigger())
        await asyncio.sleep(0)
        status = t.status()
        release.set()
        await run

        assert (status.phase, status.running_since) == (TaskPhase.RUNNING, now)

    async def test_stop_all_stops_every_task_running_here(self):
        # Each in its run, which takes a few turns to end once cancelled.
        started = [asyncio.Event(), asyncio.Event()]
        tasks = [
            TestStopping.slow_to_end(name, event)
            for name, event in zip('AB', started, strict=True)
        ]
        for t in tasks:
            t.start()
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started)), 5)

        await tle_tasks.stop_all()

        assert [t.asyncio_task.done() for t in tasks] == [True, True]

    async def test_stop_all_stops_a_task_started_as_it_stops(self):
        # As an update task can start its monitor just as the bot closes.
        later = Task('Monitor', noop, Waiter.fixed_delay(3600))
        started = asyncio.Event()

        async def func(arg):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                later.start()

        first = Task('Update', func, Waiter.fixed_delay(3600))
        first.start()
        await asyncio.wait_for(started.wait(), 5)

        await asyncio.wait_for(tle_tasks.stop_all(), 5)

        assert not first.running
        assert not later.running


class TestTaskCodeforcesCalls:
    async def test_a_task_started_by_a_command_waits_as_background_work(self):
        # Such as one a command starts: its runs outlive the command.
        counted = []
        ran = asyncio.Event()

        async def func(arg):
            counted.append(cf._from_a_command())
            ran.set()

        t = Task('test', func, Waiter.fixed_delay(60, run_first=False))

        async def command():
            cf.calls_from_command()
            t.start()
            # Still running: the run would count as the command's otherwise.
            await asyncio.wait_for(ran.wait(), 5)

        try:
            await asyncio.create_task(command())
        finally:
            await t.stop()
        assert counted == [False]
