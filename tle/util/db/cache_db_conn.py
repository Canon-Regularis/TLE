import json
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, cast

from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations import open_database
from tle.util import codeforces_api as cf
from tle.util.db import cache_migrations


class _TupleRowDatabase(Database):
    """The cache database's connection, as the type checker sees it: it has
    no row factory, so its rows are plain tuples.
    """

    if TYPE_CHECKING:

        async def fetchone(  # type: ignore[override]  # no row factory: tuples, not Row
            self, sql: str, params: Sequence[Any] = ()
        ) -> tuple[Any, ...] | None: ...

        async def fetchall(  # type: ignore[override]  # no row factory: tuples, not Row
            self, sql: str, params: Sequence[Any] = ()
        ) -> list[tuple[Any, ...]]: ...


_PROBLEM2_UPSERT = """
    INSERT INTO problem2 (
        contest_id, problemset_name, [index], name, type, points, rating, tags
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (contest_id, [index]) DO UPDATE SET
        problemset_name = excluded.problemset_name,
        name = excluded.name,
        type = excluded.type,
        points = excluded.points,
        rating = excluded.rating,
        tags = excluded.tags
"""


# The most ids bound in one query: SQLite before 3.32 takes 999 parameters.
_CHUNK = 500


def _chunks(ids: list[int]) -> Iterator[list[int]]:
    for start in range(0, len(ids), _CHUNK):
        yield ids[start : start + _CHUNK]


class CacheDbConn:
    """The cache of Codeforces data, in one SQLite file.

    Each method is atomic: a change of several statements runs in one
    transaction. ``transaction()`` groups several calls into one.
    """

    def __init__(self, db_file: str) -> None:
        self.db_file = db_file
        self._db: Database | None = None

    @property
    def database(self) -> _TupleRowDatabase:
        assert self._db is not None, 'Database not connected. Call connect() first.'
        return cast(_TupleRowDatabase, self._db)  # opened with no row factory

    def transaction(self) -> AbstractAsyncContextManager[_TupleRowDatabase]:
        """One transaction for the calls in the block (see ``Database``)."""
        return cast(
            AbstractAsyncContextManager[_TupleRowDatabase],
            self.database.transaction(),  # which gives the database itself
        )

    async def connect(self) -> None:
        """Open the database, bringing its schema up to date first (see
        ``cache_migrations``). The file isn't backed up: it can be deleted and
        refilled.
        """
        self._db = await open_database(
            self.db_file,
            cache_migrations.MIGRATIONS,
            backup=False,
            name='TLE cache database',
            synchronous='NORMAL',
            foreign_keys=False,
            row_factory=None,
        )

    async def cache_contests(self, contests: list[Any]) -> int:
        query = """
            INSERT INTO contest (
                id, name, start_time, duration, type, phase, prepared_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                name = excluded.name,
                start_time = excluded.start_time,
                duration = excluded.duration,
                type = excluded.type,
                phase = excluded.phase,
                prepared_by = excluded.prepared_by
        """
        return await self.database.executemany(query, contests)

    async def fetch_contests(self) -> list[cf.Contest]:
        query = """
            SELECT id, name, start_time, duration, type, phase, prepared_by FROM contest
        """
        res = await self.database.fetchall(query)
        return [cf.Contest._make(contest) for contest in res]

    @staticmethod
    def _squish_tags(problem: cf.Problem) -> tuple[Any, ...]:
        return (
            problem.contestId,
            problem.problemsetName,
            problem.index,
            problem.name,
            problem.type,
            problem.points,
            problem.rating,
            json.dumps(problem.tags),
        )

    async def cache_problems(self, problems: list[cf.Problem]) -> int:
        """Replace the stored problem list with ``problems``, one per contest
        and index, in one transaction; the number stored.
        """
        query = """
            INSERT INTO problem (
                contest_id, problemset_name, [index], name, type, points, rating, tags
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        async with self.transaction() as db:
            await db.execute('DELETE FROM problem')
            return await db.executemany(query, list(map(self._squish_tags, problems)))

    @staticmethod
    def _unsquish_tags(problem: tuple[Any, ...]) -> cf.Problem:
        args = problem[:-1]
        tags: list[str] = json.loads(problem[-1])
        return cf.Problem._make((*args, tags))

    async def fetch_problems(self) -> list[cf.Problem]:
        query = """
            SELECT
                contest_id, problemset_name, [index], name, type, points, rating, tags
            FROM problem
        """
        res = await self.database.fetchall(query)
        return list(map(self._unsquish_tags, res))

    @staticmethod
    def _change_row(change: cf.RatingChange) -> tuple[Any, ...]:
        return (
            change.contestId,
            change.handle,
            change.rank,
            change.ratingUpdateTimeSeconds,
            change.oldRating,
            change.newRating,
        )

    async def save_rating_changes(self, changes: list[cf.RatingChange]) -> int:
        query = """
            INSERT INTO rating_change (
                contest_id, handle, rank, rating_update_time, old_rating, new_rating
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (contest_id, handle) DO UPDATE SET
                rank = excluded.rank,
                rating_update_time = excluded.rating_update_time,
                old_rating = excluded.old_rating,
                new_rating = excluded.new_rating
        """
        return await self.database.executemany(
            query, [self._change_row(change) for change in changes]
        )

    async def replace_rating_changes(
        self, contest_ids: Iterable[int], changes: list[cf.RatingChange]
    ) -> int:
        """Replace the saved rating changes of the contests ``contest_ids`` with
        ``changes``, in one transaction: a reader sees the old changes or the
        new, never a contest without them.
        """
        async with self.transaction() as db:
            await db.executemany(
                'DELETE FROM rating_change WHERE contest_id = ?',
                [(contest_id,) for contest_id in contest_ids],
            )
            return await self.save_rating_changes(changes)

    async def clear_rating_changes(self, contest_id: int | None = None) -> None:
        if contest_id is None:
            await self.database.execute('DELETE FROM rating_change')
        else:
            await self.database.execute(
                'DELETE FROM rating_change WHERE contest_id = ?', (contest_id,)
            )

    async def get_users_with_more_than_n_contests(
        self, time_cutoff: int, n: int
    ) -> list[str]:
        query = """
            SELECT
                handle,
                COUNT(*) AS num_contests
            FROM rating_change
            GROUP BY handle
            HAVING num_contests >= ? AND MAX(rating_update_time) >= ?
        """
        res = await self.database.fetchall(query, (n, time_cutoff))
        return [user[0] for user in res]

    async def get_all_rating_changes(self) -> Iterator[cf.RatingChange]:
        query = """
            SELECT
                contest_id,
                name,
                handle,
                rank,
                rating_update_time,
                old_rating,
                new_rating
            FROM rating_change r
            LEFT JOIN contest c ON r.contest_id = c.id
            ORDER BY rating_update_time
        """
        res = await self.database.fetchall(query)
        return (cf.RatingChange._make(change) for change in res)

    async def get_latest_rating_by_handle(self) -> dict[str, int]:
        """Return {handle: latest_new_rating} without loading the full table."""
        query = """
            SELECT handle, new_rating, MAX(rating_update_time)
            FROM rating_change
            GROUP BY handle
        """
        rows = await self.database.fetchall(query)
        return {handle: new_rating for handle, new_rating, _ in rows}

    async def get_rating_changes_for_contest(
        self, contest_id: int
    ) -> list[cf.RatingChange]:
        query = """
            SELECT
                contest_id,
                name,
                handle,
                rank,
                rating_update_time,
                old_rating,
                new_rating
            FROM rating_change r
            LEFT JOIN contest c ON r.contest_id = c.id
            WHERE r.contest_id = ?
        """
        res = await self.database.fetchall(query, (contest_id,))
        return [cf.RatingChange._make(change) for change in res]

    async def has_rating_changes_saved(self, contest_id: int) -> bool:
        query = 'SELECT contest_id FROM rating_change WHERE contest_id = ?'
        return await self.database.fetchone(query, (contest_id,)) is not None

    async def contests_with_rating_changes(
        self, contest_ids: Iterable[int]
    ) -> set[int]:
        """Those of ``contest_ids`` with rating changes saved, a few queries
        for any number of contests.
        """
        found: set[int] = set()
        for chunk in _chunks(list(contest_ids)):
            # Each id is looked up in the index, rather than reading every
            # contest id in the table.
            values = ', '.join('(?)' for _ in chunk)
            query = f"""
                WITH ids (id) AS (VALUES {values})
                SELECT id FROM ids
                WHERE EXISTS (SELECT 1 FROM rating_change WHERE contest_id = ids.id)
            """
            found.update(row[0] for row in await self.database.fetchall(query, chunk))
        return found

    async def get_rating_changes_for_handle(self, handle: str) -> list[cf.RatingChange]:
        query = """
            SELECT
                contest_id,
                name,
                handle,
                rank,
                rating_update_time,
                old_rating,
                new_rating
            FROM rating_change r
            LEFT JOIN contest c ON r.contest_id = c.id
            WHERE r.handle = ?
        """
        res = await self.database.fetchall(query, (handle,))
        return [cf.RatingChange._make(change) for change in res]

    async def cache_problemset(self, problemset: list[cf.Problem]) -> int:
        return await self.database.executemany(
            _PROBLEM2_UPSERT, list(map(self._squish_tags, problemset))
        )

    async def replace_problemset(
        self, contest_id: int, problemset: list[cf.Problem]
    ) -> int:
        """Replace the stored problems of contest ``contest_id`` with
        ``problemset``, the contest's problems, in one transaction.
        """
        async with self.transaction() as db:
            rc = await db.executemany(
                _PROBLEM2_UPSERT, list(map(self._squish_tags, problemset))
            )
            indices = [problem.index for problem in problemset]
            await db.execute(
                'DELETE FROM problem2 WHERE contest_id = ? AND [index] NOT IN'
                f' ({", ".join("?" * len(indices))})',
                (contest_id, *indices),
            )
            return rc

    async def fetch_problems2(self) -> list[cf.Problem]:
        query = """
            SELECT
                contest_id, problemset_name, [index], name, type, points, rating, tags
            FROM problem2
        """
        res = await self.database.fetchall(query)
        return list(map(self._unsquish_tags, res))

    async def clear_problemset(self, contest_id: int | None = None) -> None:
        if contest_id is None:
            await self.database.execute('DELETE FROM problem2')
        else:
            await self.database.execute(
                'DELETE FROM problem2 WHERE contest_id = ?', (contest_id,)
            )

    async def fetch_problemset(self, contest_id: int) -> list[cf.Problem]:
        query = """
            SELECT
                contest_id, problemset_name, [index], name, type, points, rating, tags
            FROM problem2
            WHERE contest_id = ?
        """
        res = await self.database.fetchall(query, (contest_id,))
        return list(map(self._unsquish_tags, res))

    async def fetch_problemsets(
        self, contest_ids: Iterable[int]
    ) -> dict[int, list[cf.Problem]]:
        """The problems of each of ``contest_ids`` that has any, a few queries
        for any number of contests.
        """
        problemsets: dict[int, list[cf.Problem]] = {}
        for chunk in _chunks(list(dict.fromkeys(contest_ids))):
            query = f"""
                SELECT
                    contest_id, problemset_name, [index], name, type, points,
                    rating, tags
                FROM problem2
                WHERE contest_id IN ({', '.join('?' * len(chunk))})
            """
            for row in await self.database.fetchall(query, chunk):
                problem = self._unsquish_tags(row)
                contest_id = problem.contestId
                assert contest_id is not None  # chosen by it
                problemsets.setdefault(contest_id, []).append(problem)
        return problemsets

    async def fetch_problem_counts(self) -> dict[int, int]:
        """How many problems are stored for each contest that has any."""
        query = 'SELECT contest_id, COUNT(*) FROM problem2 GROUP BY contest_id'
        return {
            contest_id: count
            for contest_id, count in await self.database.fetchall(query)
        }

    async def problemset_empty(self) -> bool:
        return await self.database.fetchone('SELECT 1 FROM problem2') is None

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()

    async def get_problemset_from_contest(self, contest_id: int) -> list[cf.Problem]:
        return await self.fetch_problemset(contest_id)
