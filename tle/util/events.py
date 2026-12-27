import asyncio
import logging
from collections.abc import Callable
from typing import Any, overload

from discord.ext import commands

from tle.util import codeforces_api as cf

# Event types


class Event:
    """Base class for events."""

    pass


class ContestListRefresh(Event):
    def __init__(self, contests: list[cf.Contest]) -> None:
        self.contests = contests


class RatingChangesUpdate(Event):
    def __init__(
        self, *, contest: cf.Contest, rating_changes: list[cf.RatingChange]
    ) -> None:
        self.contest = contest
        self.rating_changes = rating_changes


# Event errors


class EventError(commands.CommandError):
    pass


class ListenerNotRegistered(EventError):
    def __init__(self, listener: 'Listener') -> None:
        super().__init__(
            f'Listener {listener.name} is not registered for event'
            f' {listener.event_cls.__name__}.'
        )


# Event system


class Subscription:
    """The events of one type sent since it was opened, kept in order until
    taken; see ``EventSystem.subscribe``.
    """

    def __init__(self, event_sys: 'EventSystem', event_cls: type[Event]) -> None:
        self.event_cls = event_cls
        self._event_sys = event_sys
        self._queue: asyncio.Queue[Event] = asyncio.Queue()

    def put(self, event: Event) -> None:
        self._queue.put_nowait(event)

    async def get(self) -> Event:
        """The oldest event not yet taken, once there is one."""
        return await self._queue.get()

    def close(self) -> None:
        """Stop keeping events; closing it again does nothing."""
        self._event_sys.unsubscribe(self)


class EventSystem:
    """Rudimentary event system.

    An event reaches each listener and each open subscription, then the
    one-off waits of ``wait_for``. A subscription keeps the events that come
    while its owner is busy, which a one-off wait would miss.
    """

    def __init__(self) -> None:
        self.listeners_by_event: dict[type[Event], set[Listener]] = {}
        self.futures_by_event: dict[type[Event], list[asyncio.Future[Event]]] = {}
        self.subscriptions_by_event: dict[type[Event], list[Subscription]] = {}
        self.logger = logging.getLogger(self.__class__.__name__)

    def subscribe(self, event_cls: type[Event]) -> Subscription:
        """Keep each event of ``event_cls`` sent from now on, until closed."""
        subscription = Subscription(self, event_cls)
        self.subscriptions_by_event.setdefault(event_cls, []).append(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        subscriptions = self.subscriptions_by_event.get(subscription.event_cls, [])
        if subscription in subscriptions:
            subscriptions.remove(subscription)

    def add_listener(self, listener: 'Listener') -> None:
        listeners = self.listeners_by_event.setdefault(listener.event_cls, set())
        listeners.add(listener)

    def remove_listener(self, listener: 'Listener') -> None:
        try:
            self.listeners_by_event[listener.event_cls].remove(listener)
        except KeyError:
            raise ListenerNotRegistered(listener)

    async def wait_for(
        self, event_cls: type[Event], *, timeout: float | None = None
    ) -> Event:
        future = asyncio.get_running_loop().create_future()
        futures = self.futures_by_event.setdefault(event_cls, [])
        futures.append(future)
        return await asyncio.wait_for(future, timeout)

    def dispatch(self, event_cls: type[Event], *args: Any, **kwargs: Any) -> None:
        self.logger.info(f'Dispatching event `{event_cls.__name__}`')
        event = event_cls(*args, **kwargs)
        for listener in self.listeners_by_event.get(event_cls, []):
            listener.trigger(event)
        for subscription in self.subscriptions_by_event.get(event_cls, []):
            subscription.put(event)
        futures = self.futures_by_event.pop(event_cls, [])
        for future in futures:
            if not future.done():
                future.set_result(event)


# Listener


def _ensure_coroutine_func(func: Callable[..., Any]) -> None:
    if not asyncio.iscoroutinefunction(func):
        raise TypeError('The listener function must be a coroutine function.')


class Listener:
    """A listener for a particular event.

    A listener must have a name, the event it should listen to and a coroutine
    function `func` that is called when the event is dispatched.
    """

    def __init__(
        self,
        name: str,
        event_cls: type[Event],
        func: Callable[..., Any],
        *,
        with_lock: bool = False,
    ) -> None:
        """Initialize the listener.

        `with_lock` controls whether execution of `func` should be guarded by
        an asyncio.Lock.
        """
        _ensure_coroutine_func(func)
        self.name = name
        self.event_cls = event_cls
        self.func = func
        self.lock = asyncio.Lock() if with_lock else None
        self.logger = logging.getLogger(self.__class__.__name__)
        # The runs going on: the event loop keeps only a weak reference to a
        # task, so one that nothing else holds could vanish part way.
        self._runs: set[asyncio.Task[None]] = set()

    def trigger(self, event: Event) -> None:
        run = asyncio.create_task(self._trigger(event), name=f'listener:{self.name}')
        self._runs.add(run)
        run.add_done_callback(self._runs.discard)

    async def idle(self) -> None:
        """Wait until no run of the listener is going on."""
        while self._runs:
            await asyncio.wait(set(self._runs))

    async def _trigger(self, event: Event) -> None:
        # Background work, even for an event a command dispatched: it waits
        # its turn for Codeforces however long the queue.
        cf.calls_in_background()
        try:
            if self.lock:
                async with self.lock:
                    await self.func(event)
            else:
                await self.func(event)
        except asyncio.CancelledError:
            raise
        except:
            self.logger.exception(f'Exception in listener `{self.name}`.')

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Listener) and (self.event_cls, self.func) == (
            other.event_cls,
            other.func,
        )

    def __hash__(self) -> int:
        return hash((self.event_cls, self.func))


class ListenerSpec:
    """A descriptor intended to be an interface between an instance and its listeners.

    It creates the expected listener when `__get__` is called from an instance
    for the first time. No two listener specs in the same class should have the
    same name.
    """

    def __init__(
        self,
        name: str,
        event_cls: type[Event],
        func: Callable[..., Any],
        *,
        with_lock: bool = False,
    ) -> None:
        """Initialize the listener spec.

        `with_lock` controls whether execution of `func` should be guarded by
        an asyncio.Lock.
        """
        _ensure_coroutine_func(func)
        self.name = name
        self.event_cls = event_cls
        self.func = func
        self.with_lock = with_lock

    @overload
    def __get__(self, instance: None, owner: type) -> 'ListenerSpec': ...

    @overload
    def __get__(self, instance: object, owner: type) -> 'Listener': ...

    def __get__(self, instance: Any, owner: type) -> 'ListenerSpec | Listener':
        if instance is None:
            return self
        try:
            listeners: dict[str, Listener] = instance.___listeners___
        except AttributeError:
            listeners = instance.___listeners___ = {}
        if self.name not in listeners:
            # In Python <=3.7 iscoroutinefunction returns False for async
            # functions wrapped by functools.partial.
            # TODO: Use functools.partial when we move to Python 3.8.
            async def wrapper(event: Event) -> None:
                await self.func(instance, event)

            listeners[self.name] = Listener(
                self.name, self.event_cls, wrapper, with_lock=self.with_lock
            )
        return listeners[self.name]


def listener(
    *, name: str, event_cls: type[Event], with_lock: bool = False
) -> Callable[[Callable[..., Any]], Listener]:
    """Returns a decorator that creates a `Listener` with the given options."""

    def decorator(func: Callable[..., Any]) -> Listener:
        return Listener(name, event_cls, func, with_lock=with_lock)

    return decorator


def listener_spec(
    *, name: str, event_cls: type[Event], with_lock: bool = False
) -> Callable[[Callable[..., Any]], ListenerSpec]:
    """Returns a decorator that creates a `ListenerSpec` with the given options."""

    def decorator(func: Callable[..., Any]) -> ListenerSpec:
        return ListenerSpec(name, event_cls, func, with_lock=with_lock)

    return decorator
