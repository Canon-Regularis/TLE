import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from tle.util import codeforces_api as cf, tasks
from tle.util.cache._common import CacheError

if TYPE_CHECKING:
    from tle.util.cache.cache_system import CacheSystem


# A problem's key: its contest and its index there.
ProblemKey = tuple[int | None, str]


def problem_key(problem: cf.Problem) -> ProblemKey:
    return (problem.contestId, problem.index)


class ProblemCache:
    """Codeforces' rated problems, one per contest and index.

    A problem set in two contests that start together, such as both divisions
    of a round, is one problem: Codeforces lists it under one of them. Problems
    of the same name in other contests are different problems, and all kept.
    """

    _RELOAD_INTERVAL = 6 * 60 * 60

    def __init__(self, cache_master: 'CacheSystem') -> None:
        self.cache_master = cache_master

        # A tuple, which every reader shares: none may change it.
        self.problems: tuple[cf.Problem, ...] = ()
        # Each problem by its key, and by its name: of several problems with
        # one name, the one of the earliest contest.
        self.problem_by_key: dict[ProblemKey, cf.Problem] = {}
        self.problem_by_name: dict[str, cf.Problem] = {}
        self.problems_last_cache: float = 0

        self.reload_lock = asyncio.Lock()
        self.reload_exception: Exception | None = None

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
            if not self.cache_master.contest_cache.loaded.is_set():
                # Problems are kept only for the contests known.
                raise CacheError(
                    "The contest list isn't loaded yet. Try again in a minute."
                )
            assert isinstance(self._update_task, tasks.Task)
            await self._update_task.manual_trigger()

        if self.reload_exception:
            raise self.reload_exception

    def find(
        self, name: str, contest_id: int | None, index: str | None
    ) -> cf.Problem | None:
        """The problem of contest ``contest_id`` at ``index``, or failing
        that, the one named ``name``.
        """
        if index is not None:
            problem = self.problem_by_key.get((contest_id, index))
            if problem is not None:
                return problem
        return self.problem_by_name.get(name)

    def _set(
        self, problems: list[cf.Problem], by_key: dict[ProblemKey, cf.Problem]
    ) -> None:
        self.problems = tuple(problems)
        self.problem_by_key = by_key
        self.problem_by_name = {}
        for problem in sorted(problems, key=_by_contest):
            self.problem_by_name.setdefault(problem.name, problem)

    async def _try_disk(self) -> None:
        async with self.reload_lock:
            problems = await self.cache_master.conn.fetch_problems()
            if not problems:
                self.logger.info('Problem cache on disk is empty.')
                return
            self._set(problems, {problem_key(problem): problem for problem in problems})
            self.logger.info(f'{len(self.problems)} problems fetched from disk')

    @tasks.task_spec(
        name='ProblemCacheUpdate', waiter=tasks.Waiter.fixed_delay(_RELOAD_INTERVAL)
    )
    async def _update_task(self, _: Any) -> None:
        # Problems are kept only for the contests known: before the first
        # contest list, none would be. Waited for outside the lock, which a
        # manual reload would wait for too.
        await self.cache_master.contest_cache.loaded.wait()
        async with self.reload_lock:
            await self._reload_problems()
        self.reload_exception = None

    @_update_task.exception_handler()
    async def _update_task_exception_handler(self, ex: Exception) -> None:
        self.reload_exception = ex

    async def _reload_problems(self) -> None:
        problems, _ = await cf.problemset.problems()
        await self._update(problems)

    async def _update(self, problems: list[cf.Problem]) -> None:
        self.logger.info(f'{len(problems)} problems fetched from API')
        contest_by_id = self.cache_master.contest_cache.contest_by_id
        kept: list[cf.Problem] = []
        by_key: dict[ProblemKey, cf.Problem] = {}
        # The problem kept for each name and start: of contests that start
        # together, the earliest by ID.
        twins: dict[tuple[str, Any], cf.Problem] = {}
        for problem in sorted(problems, key=_by_contest):
            contest_id = problem.contestId
            contest = None if contest_id is None else contest_by_id.get(contest_id)
            if contest is None or not problem.has_metadata():
                continue
            start = contest.startTimeSeconds
            moment = contest_id if start is None else start
            twin = twins.setdefault((problem.name, moment), problem)
            if twin is problem:
                kept.append(problem)
            by_key[problem_key(problem)] = twin
        if not kept:
            # Never a full list replaced by an empty one: the problems known
            # stay until the next reload.
            self.logger.warning(
                f'No problem of the {len(problems)} fetched is of a known contest; '
                f'the {len(self.problems)} known are kept.'
            )
            return
        self.logger.info(f'Keeping {len(kept)} problems')

        self._set(kept, by_key)
        self.problems_last_cache = time.time()

        rc = await self.cache_master.conn.cache_problems(list(self.problems))
        self.logger.info(f'{rc} problems stored in database')


def _by_contest(problem: cf.Problem) -> tuple[int, str]:
    """Problems in order of contest, then index: a problem without a contest
    last.
    """
    contest_id = problem.contestId
    return (contest_id if contest_id is not None else 1 << 62, problem.index)
