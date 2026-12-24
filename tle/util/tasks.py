import asyncio
import enum
import logging
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from discord.ext import commands

import tle.util.codeforces_common as cf_common
from tle.util import codeforces_api as cf
from tle.util.events import Event, Subscription

# A wait that fails is tried again after a pause: a minute, doubling up to half
# an hour, until a wait succeeds.
WAIT_RETRY_FIRST = 60.0
WAIT_RETRY_MAX = 30 * 60.0
# The longest last error kept, as KCPC's scheduler keeps its jobs'.
_MAX_ERROR_LENGTH = 500

# How a task pauses after a failed wait: tests replace it.
_pause = asyncio.sleep


def _now() -> datetime:
    return datetime.now(timezone.utc)


def describe_error(error: BaseException) -> str:
    """``'Type: message'``, cut to fit a status."""
    message = str(error)
    text = f'{type(error).__name__}: {message}' if message else type(error).__name__
    if len(text) <= _MAX_ERROR_LENGTH:
        return text
    return text[: _MAX_ERROR_LENGTH - 1] + '\N{HORIZONTAL ELLIPSIS}'


class TaskError(commands.CommandError):
    pass


class WaiterRequired(TaskError):
    def __init__(self, name: str) -> None:
        super().__init__(f'No waiter set for task `{name}`')


class TaskAlreadyRunning(TaskError):
    def __init__(self, name: str) -> None:
        super().__init__(f'Attempt to start task `{name}` which is already running')


def _ensure_coroutine_func(func: Callable[..., Any]) -> None:
    if not asyncio.iscoroutinefunction(func):
        raise TypeError('The decorated function must be a coroutine function.')


class TaskPhase(enum.Enum):
    """What a task is doing."""

    RUNNING = 'running'  # a run, scheduled or manual, is going on
    WAITING = 'waiting'  # for its next run
    RETRYING = 'retrying'  # its wait failed: it pauses, then waits again
    STOPPED = 'stopped'  # stopped, or never started since
    ENDED = 'ended'  # it ended without being stopped: logged as a bug


@dataclass(frozen=True)
class TaskStatus:
    """What a task is doing, and how its runs went.

    ``next_run`` is when a timed wait, or a pause after a failed wait, ends;
    ``waits_for`` names the event an event waiter waits for. ``last_run`` is
    when the latest run ended, manual ones too. ``failures`` counts the failed
    runs and waits since the last run that succeeded, and ``last_error``
    describes the latest of them.
    """

    name: str
    phase: TaskPhase
    next_run: datetime | None
    waits_for: str | None
    running_since: datetime | None
    last_run: datetime | None
    failures: int
    last_error: str | None


class Waiter:
    def __init__(
        self,
        func: Callable[..., Any],
        *,
        run_first: bool = False,
        needs_instance: bool = False,
        opens: Callable[[], Subscription] | None = None,
        delay: float | Callable[..., float] | None = None,
        waits_for: str | None = None,
    ) -> None:
        """Initializes a waiter with the given coroutine function `func`.

        `run_first` indicates whether this waiter should be run before the task's `func`
        when run for the first time. `needs_instance` indicates whether a self argument
        is required by the `func`. `opens`, if given, opens a subscription as each
        task that waits with this waiter starts; it is passed to `func`, after any
        self argument, and closed as the task stops.

        `delay`, if known, is how long each wait takes, in seconds: a number, or
        a function that tells it, given the self argument if `needs_instance`.
        `waits_for` names the event that ends each wait. Both are only shown in
        the task's status.
        """
        _ensure_coroutine_func(func)
        self.func = func
        self.run_first = run_first
        self.needs_instance = needs_instance
        self.opens = opens
        self.delay = delay
        self.waits_for = waits_for

    def open(self) -> Subscription | None:
        """What a task that starts waiting with this waiter keeps; see `opens`."""
        return None if self.opens is None else self.opens()

    def delay_for(self, instance: Any = None) -> float | None:
        """How long the next wait takes, in seconds, if known."""
        if callable(self.delay):
            return self.delay(instance) if self.needs_instance else self.delay()
        return self.delay

    async def wait(
        self, instance: Any = None, subscription: Subscription | None = None
    ) -> Any:
        args = [instance] if self.needs_instance else []
        if self.opens is not None:
            args.append(subscription)
        return await self.func(*args)

    @staticmethod
    def fixed_delay(delay: float, run_first: bool = False) -> 'Waiter':
        """Returns a waiter that always waits for a fixed time.

        `delay` is in seconds and the waiter returns the time waited.
        """

        async def wait_func() -> float:
            await asyncio.sleep(delay)
            return delay

        return Waiter(wait_func, run_first=run_first, delay=delay)

    @staticmethod
    def for_event(event_cls: type[Event], run_first: bool = True) -> 'Waiter':
        """Returns a waiter that waits for the given event.

        The waiter returns the event. Each task that waits with it keeps the
        events sent from the moment it starts, so one sent while the task
        runs is waited for next, not missed.
        """

        def subscribe() -> Subscription:
            return cf_common.event_sys.subscribe(event_cls)

        async def wait_func(subscription: Subscription) -> Event:
            return await subscription.get()

        return Waiter(
            wait_func,
            run_first=run_first,
            opens=subscribe,
            waits_for=event_cls.__name__,
        )


class ExceptionHandler:
    def __init__(
        self, func: Callable[..., Any], *, needs_instance: bool = False
    ) -> None:
        """Initializes an exception handler with the given coroutine function `func`.

        `needs_instance` indicates whether a self argument is required by the `func`.
        """
        _ensure_coroutine_func(func)
        self.func = func
        self.needs_instance = needs_instance

    async def handle(self, exception: Exception, instance: Any = None) -> None:
        if self.needs_instance:
            await self.func(instance, exception)
        else:
            await self.func(exception)


# Every task started, while it exists: what ;meta tasks shows, and what the bot
# stops as it closes.
_started: 'weakref.WeakSet[Task]' = weakref.WeakSet()


class Task:
    """A task that repeats until stopped.

    A task must have a name, a coroutine function `func` to execute
    periodically and another coroutine function `waiter` to wait on between
    calls to `func`. The return value of `waiter` is passed to `func` in the
    next call. An optional coroutine function `exception_handler` may be
    provided to which exceptions will be reported. An exception is logged
    first: a Codeforces error as information, anything else as a warning with
    its traceback.

    A wait that fails is tried again after a pause (see WAIT_RETRY_FIRST), so
    no error ends the task. One that ends anyway, other than by `stop`, is
    logged as an error.
    """

    def __init__(
        self,
        name: str,
        func: Callable[..., Any],
        waiter: Waiter | None,
        exception_handler: ExceptionHandler | None = None,
        *,
        instance: Any = None,
    ) -> None:
        """`instance`, if present, is passed as the first argument to `func`."""
        _ensure_coroutine_func(func)
        self.name = name
        self.func = func
        self._waiter = waiter
        self._exception_handler = exception_handler
        self.instance = instance
        self.asyncio_task: asyncio.Task[None] | None = None
        self._subscription: Subscription | None = None
        self.logger = logging.getLogger(self.__class__.__name__)
        # The event loop it was last started on, and the asyncio tasks that
        # stop() cancelled, whose end is expected.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopping: set[asyncio.Task[None]] = set()
        # Its status (see TaskStatus).
        self._ended = False
        self._retrying = False
        self._next_run: datetime | None = None
        self._running_since: datetime | None = None
        self._last_run: datetime | None = None
        self._failures = 0
        self._last_error: str | None = None

    def waiter(
        self,
        run_first: bool = False,
        *,
        delay: float | Callable[[], float] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator that sets the coroutine as the waiter for this Task."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._waiter = Waiter(func, run_first=run_first, delay=delay)
            return func

        return decorator

    def exception_handler(self) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator that sets the function as the exception handler for this Task."""

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._exception_handler = ExceptionHandler(func)
            return func

        return decorator

    @property
    def running(self) -> bool:
        return self.asyncio_task is not None and not self.asyncio_task.done()

    def status(self) -> TaskStatus:
        """What the task is doing, and how its runs went."""
        if self._running_since is not None:
            phase = TaskPhase.RUNNING
        elif self.running:
            phase = TaskPhase.RETRYING if self._retrying else TaskPhase.WAITING
        else:
            phase = TaskPhase.ENDED if self._ended else TaskPhase.STOPPED
        waiting = phase in (TaskPhase.WAITING, TaskPhase.RETRYING)
        waits_for = None
        if phase is TaskPhase.WAITING and self._waiter is not None:
            waits_for = self._waiter.waits_for
        return TaskStatus(
            name=self.name,
            phase=phase,
            next_run=self._next_run if waiting else None,
            waits_for=waits_for,
            running_since=self._running_since,
            last_run=self._last_run,
            failures=self._failures,
            last_error=self._last_error,
        )

    def start(self) -> None:
        """Starts up the task."""
        if self._waiter is None:
            raise WaiterRequired(self.name)
        if self.running:
            raise TaskAlreadyRunning(self.name)
        self.logger.info(f'Starting up task `{self.name}`.')
        # One that ended without stop() may have left its subscription open.
        self._close_subscription()
        # Before the task first runs: what is sent meanwhile is kept.
        self._subscription = self._waiter.open()
        self._ended = False
        self._loop = asyncio.get_running_loop()
        task = asyncio.create_task(self._task(), name=f'tle-task:{self.name}')
        task.add_done_callback(self._on_done)
        self.asyncio_task = task
        _started.add(self)

    async def manual_trigger(self, arg: Any = None) -> None:
        """Manually triggers the `func` with the optionally provided `arg`."""
        self.logger.info(f'Manually triggering task `{self.name}`.')
        await self._execute_func(arg)

    async def stop(self) -> None:
        """Stops the task, interrupting the currently running coroutines, and
        waits until it has ended: it can be started again at once. A task that
        stops itself ends as this call raises its cancellation: its wait is
        the first thing the cancellation interrupts.
        """
        self._close_subscription()
        task = self.asyncio_task
        if task is None or task.done():
            return
        self.logger.info(f'Stopping task `{self.name}`.')
        self._stopping.add(task)
        task.cancel()
        await asyncio.wait({task})

    def _close_subscription(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None

    def _stopping_now(self) -> bool:
        """Whether the code running is this task, being stopped. An error then,
        such as one in a ``finally`` block, ends the task rather than being
        ignored: ignored, it would swallow the cancellation, and ``stop`` would
        wait for ever.
        """
        return asyncio.current_task() in self._stopping

    def _on_done(self, task: 'asyncio.Task[None]') -> None:
        if task in self._stopping:
            self._stopping.discard(task)
            if not task.cancelled():
                error = task.exception()
                if error is not None:
                    # Stopping it was expected, but not this.
                    self._record_failure(error)
                    self.logger.error(
                        f'Task `{self.name}` failed as it stopped.', exc_info=error
                    )
            return
        if task is self.asyncio_task:
            self._ended = True
        if task.cancelled():
            # As the event loop closes, say: not a fault of the task.
            self.logger.info(f'Task `{self.name}` was cancelled without being stopped.')
            return
        error = task.exception()
        if error is not None:
            self._record_failure(error)
        self.logger.error(f'Task `{self.name}` ended unexpectedly.', exc_info=error)

    def _record_failure(self, error: BaseException) -> None:
        self._failures += 1
        self._last_error = describe_error(error)

    async def _task(self) -> None:
        # Background work, even when a command started the task: it waits its
        # turn for Codeforces however long the queue.
        cf.calls_in_background()
        assert self._waiter is not None
        arg = None
        if self._waiter.run_first:
            arg = await self._wait()
        while True:
            await self._execute_func(arg)
            arg = await self._wait()

    async def _wait(self) -> Any:
        """Wait for the next run. A wait that fails is tried again after a
        pause, which doubles from WAIT_RETRY_FIRST up to WAIT_RETRY_MAX.
        """
        assert self._waiter is not None
        failed = 0
        while True:
            try:
                try:
                    delay = self._waiter.delay_for(self.instance)
                    if delay is not None:
                        self._next_run = _now() + timedelta(seconds=delay)
                    arg = await self._waiter.wait(self.instance, self._subscription)
                finally:
                    self._next_run = None
            except Exception as ex:
                if self._stopping_now():
                    raise
                failed += 1
                pause = min(WAIT_RETRY_FIRST * 2 ** min(failed - 1, 16), WAIT_RETRY_MAX)
                self._record_failure(ex)
                # A warning the first time in a row; then, as it goes on, only
                # information.
                level = logging.WARNING if failed == 1 else logging.INFO
                self.logger.log(
                    level,
                    f'Task `{self.name}` could not wait for its next run; it waits '
                    f'again in {_minutes(pause)}.',
                    exc_info=True,
                )
                self._retrying = True
                self._next_run = _now() + timedelta(seconds=pause)
                try:
                    await _pause(pause)
                finally:
                    self._retrying = False
                    self._next_run = None
            else:
                if failed:
                    self.logger.info(
                        f'Task `{self.name}` waits again, after {failed} failed '
                        f'{"wait" if failed == 1 else "waits"}.'
                    )
                return arg

    async def _execute_func(self, arg: Any) -> None:
        self._running_since = _now()
        try:
            try:
                if self.instance is not None:
                    await self.func(self.instance, arg)
                else:
                    await self.func(arg)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                if self._stopping_now():
                    raise
                if isinstance(ex, cf.CodeforcesApiError):
                    # The task runs again, and the client warns about what
                    # matters: an outage that lasts, or a refusal it doesn't
                    # expect.
                    self.logger.info(
                        f'Task `{self.name}` stopped on a Codeforces error,'
                        f' ignoring: {ex!r}'
                    )
                else:
                    self.logger.warning(
                        f'Exception in task `{self.name}`, ignoring.', exc_info=True
                    )
                self._record_failure(ex)
                await self._handle(ex)
            else:
                self._failures = 0
                self._last_error = None
        finally:
            self._running_since = None
            self._last_run = _now()

    async def _handle(self, error: Exception) -> None:
        """Report ``error`` to the exception handler, if any. One that fails is
        logged: it ends neither the run nor the task.
        """
        if self._exception_handler is None:
            return
        try:
            await self._exception_handler.handle(error, self.instance)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._stopping_now():
                raise
            self.logger.warning(
                f'The exception handler of task `{self.name}` failed, ignoring.',
                exc_info=True,
            )


def _minutes(seconds: float) -> str:
    minutes = round(seconds / 60)
    return '1 minute' if minutes == 1 else f'{minutes} minutes'


def _here() -> list[Task]:
    """The tasks started on the running event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    return [task for task in list(_started) if task._loop is loop]


def statuses() -> list[TaskStatus]:
    """The status of each task started on this event loop, by name."""
    return sorted((task.status() for task in _here()), key=lambda status: status.name)


async def stop_all() -> None:
    """Stop every task running on this event loop, and wait until each ends;
    one that another task starts meanwhile, too.
    """
    while running := [task for task in _here() if task.running]:
        await asyncio.gather(*(task.stop() for task in running), return_exceptions=True)


class TaskSpec:
    """A descriptor intended to be an interface between an instance and its tasks.

    It creates the expected task when `__get__` is called from an instance for
    the first time. No two task specs in the same class should have the same
    name.
    """

    def __init__(
        self,
        name: str,
        func: Callable[..., Any],
        waiter: Waiter | None = None,
        exception_handler: ExceptionHandler | None = None,
    ) -> None:
        _ensure_coroutine_func(func)
        self.name = name
        self.func = func
        self._waiter = waiter
        self._exception_handler = exception_handler

    def waiter(
        self,
        run_first: bool = False,
        needs_instance: bool = True,
        *,
        delay: float | Callable[..., float] | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator that sets the coroutine as the waiter for this TaskSpec.

        `delay` is how long each wait takes, if known: given the instance, if
        `needs_instance` (see `Waiter`).
        """

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._waiter = Waiter(
                func, run_first=run_first, needs_instance=needs_instance, delay=delay
            )
            return func

        return decorator

    def exception_handler(
        self, needs_instance: bool = True
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorator that sets the coroutine as the exception handler for this TaskSpec."""  # noqa: E501

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            self._exception_handler = ExceptionHandler(
                func, needs_instance=needs_instance
            )
            return func

        return decorator

    def __get__(self, instance: Any, owner: type) -> 'TaskSpec | Task':
        if instance is None:
            return self
        try:
            tasks: dict[str, Task] = instance.___tasks___
        except AttributeError:
            tasks = instance.___tasks___ = {}
        if self.name not in tasks:
            tasks[self.name] = Task(
                self.name,
                self.func,
                self._waiter,
                self._exception_handler,
                instance=instance,
            )
        return tasks[self.name]


def task(
    *,
    name: str,
    waiter: Waiter | None = None,
    exception_handler: ExceptionHandler | None = None,
) -> Callable[[Callable[..., Any]], Task]:
    """Returns a decorator that creates a `Task` with the given options."""

    def decorator(func: Callable[..., Any]) -> Task:
        return Task(name, func, waiter, exception_handler, instance=None)

    return decorator


def task_spec(
    *,
    name: str,
    waiter: Waiter | None = None,
    exception_handler: ExceptionHandler | None = None,
) -> Callable[[Callable[..., Any]], TaskSpec]:
    """Decorator that creates a `TaskSpec` descriptor with the given options."""

    def decorator(func: Callable[..., Any]) -> TaskSpec:
        return TaskSpec(name, func, waiter, exception_handler)

    return decorator
