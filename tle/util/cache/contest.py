import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from tle.util import codeforces_api as cf, codeforces_common as cf_common, events, tasks
from tle.util.cache._common import CacheError

if TYPE_CHECKING:
    from tle.util.cache.cache_system import CacheSystem


class ContestCacheError(CacheError):
    pass


class ContestNotFound(ContestCacheError):
    def __init__(self, contest_id: int | None) -> None:
        super().__init__(f'Contest with ID `{contest_id}` not found')
        self.contest_id = contest_id


class ContestCache:
    _NORMAL_CONTEST_RELOAD_DELAY = 30 * 60
    _EXCEPTION_CONTEST_RELOAD_DELAY = 5 * 60
    _ACTIVE_CONTEST_RELOAD_DELAY = 5 * 60
    _ACTIVATE_BEFORE = 20 * 60
    # The shortest wait between reloads. Codeforces may still list a contest
    # as coming after its start, and the wait until then is over.
    _MIN_CONTEST_RELOAD_DELAY = 60

    _RUNNING_PHASES = ('CODING', 'PENDING_SYSTEM_TEST', 'SYSTEM_TEST')

    def __init__(self, cache_master: 'CacheSystem') -> None:
        self.cache_master = cache_master

        # Tuples, which every reader shares: none may change them.
        self.contests: tuple[cf.Contest, ...] = ()
        self.contest_by_id: dict[int, cf.Contest] = {}
        self.contests_by_phase: dict[str, tuple[cf.Contest, ...]] = {
            phase: () for phase in (*cf.CONTEST_PHASES, '_RUNNING')
        }
        self.contests_last_cache: float = 0
        # Set once contests have loaded, from disk or from Codeforces.
        self.loaded = asyncio.Event()

        self.reload_lock = asyncio.Lock()
        self.reload_exception: Exception | None = None
        self.next_delay: float = self._NORMAL_CONTEST_RELOAD_DELAY

        self.logger = logging.getLogger(self.__class__.__name__)

    async def run(self) -> None:
        await self._try_disk()
        assert isinstance(self._update_task, tasks.Task)
        self._update_task.start()

    async def reload_now(self) -> None:
        """Force a reload. If currently reloading it will wait until done."""
        reloading = self.reload_lock.locked()
        if reloading:
            async with self.reload_lock:
                pass
        else:
            assert isinstance(self._update_task, tasks.Task)
            await self._update_task.manual_trigger()

        if self.reload_exception:
            raise self.reload_exception

    def get_contest(self, contest_id: int | None) -> cf.Contest:
        """The contest ``contest_id``; ``ContestNotFound`` if it isn't cached,
        or is None, as a problem of no contest's contest is."""
        if contest_id is None:
            raise ContestNotFound(contest_id)
        try:
            return self.contest_by_id[contest_id]
        except KeyError:
            raise ContestNotFound(contest_id)

    async def get_problemset(self, contest_id: int) -> list[cf.Problem]:
        return await self.cache_master.conn.get_problemset_from_contest(contest_id)

    def get_contests_in_phase(self, phase: str) -> tuple[cf.Contest, ...]:
        return self.contests_by_phase[phase]

    async def _try_disk(self) -> None:
        async with self.reload_lock:
            contests = await self.cache_master.conn.fetch_contests()
            if not contests:
                self.logger.info('Contest cache on disk is empty.')
                return
            await self._update(contests, from_api=False)

    @tasks.task_spec(name='ContestCacheUpdate')
    async def _update_task(self, _: Any) -> None:
        async with self.reload_lock:
            self.next_delay = await self._reload_contests()
        self.reload_exception = None

    @_update_task.waiter(delay=lambda cache: cache.next_delay)
    async def _update_task_waiter(self) -> None:
        await asyncio.sleep(self.next_delay)

    @_update_task.exception_handler()
    async def _update_task_exception_handler(self, ex: Exception) -> None:
        self.reload_exception = ex
        self.next_delay = self._EXCEPTION_CONTEST_RELOAD_DELAY

    async def _reload_contests(self) -> float:
        contests = await cf.contest.to_list()
        delay = await self._update(contests)
        return delay

    async def _update(self, contests: list[cf.Contest], from_api: bool = True) -> float:
        self.logger.info(
            f'{len(contests)} contests fetched from {"API" if from_api else "disk"}'
        )
        if not contests:
            # Codeforces always has contests: a list of none is its fault,
            # and the contests known stay.
            self.logger.warning(
                f'Codeforces sent no contests; the {len(self.contests)} known are kept.'
            )
            return self._EXCEPTION_CONTEST_RELOAD_DELAY
        contests = sorted(
            contests, key=lambda contest: (contest.startTimeSeconds, contest.id)
        )

        if from_api:
            rc = await self.cache_master.conn.cache_contests(contests)
            self.logger.info(f'{rc} contests stored in database')

        contests_by_phase: dict[str, list[cf.Contest]] = {
            phase: [] for phase in cf.CONTEST_PHASES
        }
        contests_by_phase['_RUNNING'] = []
        contest_by_id: dict[int, cf.Contest] = {}
        for contest in contests:
            contests_by_phase[contest.phase].append(contest)
            contest_by_id[contest.id] = contest
            if contest.phase in self._RUNNING_PHASES:
                contests_by_phase['_RUNNING'].append(contest)

        now = time.time()
        delay: float = self._NORMAL_CONTEST_RELOAD_DELAY

        for contest in contests_by_phase['BEFORE']:
            start = contest.startTimeSeconds
            if start is None:
                continue
            at = start - self._ACTIVATE_BEFORE
            if at > now:
                delay = min(delay, at - now)
            else:
                delay = min(start - now, self._ACTIVE_CONTEST_RELOAD_DELAY)

        if contests_by_phase['_RUNNING']:
            delay = min(delay, self._ACTIVE_CONTEST_RELOAD_DELAY)

        self.contests = tuple(contests)
        self.contests_by_phase = {
            phase: tuple(phase_contests)
            for phase, phase_contests in contests_by_phase.items()
        }
        self.contest_by_id = contest_by_id
        self.contests_last_cache = time.time()
        self.loaded.set()

        cf_common.event_sys.dispatch(events.ContestListRefresh, list(self.contests))

        return max(delay, self._MIN_CONTEST_RELOAD_DELAY)
