"""Tests for tle.util.tasks.

Waiter, ExceptionHandler, Task, TaskSpec, decorators, and what a task logs
when it fails.
"""

import asyncio
import logging
from unittest.mock import patch

import pytest
from discord.ext import commands

# Imported before tle.util.tasks, which can't be imported first: its import of
# codeforces_common loads the caches, which import tasks back.
import tle.util.codeforces_common  # noqa: F401
from tle.util import codeforces_api as cf
from tle.util.events import ContestListRefresh, EventSystem
from tle.util.tasks import (
    ExceptionHandler,
    Task,
    TaskAlreadyRunning,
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
