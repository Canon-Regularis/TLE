# mypy: disable-error-code="no-any-return"
import json
from collections.abc import Iterable, Iterator
from contextlib import AbstractAsyncContextManager
from typing import Any

from tle.kcpc.core.db import Database
from tle.util import codeforces_api as cf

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


class CacheDbConn:
    """The cache of Codeforces data, in one SQLite file.

    Each method is atomic: a change of several statements runs in one
    transaction. ``transaction()`` groups several calls into one.
    """

    def __init__(self, db_file: str) -> None:
        self.db_file = db_file
        self._db: Database | None = None

    @property
    def database(self) -> Database:
        assert self._db is not None, 'Database not connected. Call connect() first.'
        return self._db

    def transaction(self) -> AbstractAsyncContextManager[Database]:
        """One transaction for the calls in the block (see ``Database``)."""
        return self.database.transaction()

    async def connect(self) -> None:
        self._db = await Database.open(
            self.db_file,
            name='TLE cache database',
            synchronous='NORMAL',
            foreign_keys=False,
            row_factory=None,
        )
        try:
            await self.create_tables()
        except BaseException:
            await self._db.close()
            raise

    async def create_tables(self) -> None:
        async with self.transaction() as db:
            # Table for contests from the contest.list endpoint.
            await db.execute(
                'CREATE TABLE IF NOT EXISTS contest ('
                'id             INTEGER NOT NULL,'
                'name           TEXT,'
                'start_time     INTEGER,'
                'duration       INTEGER,'
                'type           TEXT,'
                'phase          TEXT,'
                'prepared_by    TEXT,'
                'PRIMARY KEY (id)'
                ')'
            )

            # Table for problems from the problemset.problems endpoint.
            await db.execute(
                'CREATE TABLE IF NOT EXISTS problem ('
                'contest_id       INTEGER,'
                'problemset_name  TEXT,'
                '[index]          TEXT,'
                'name             TEXT NOT NULL,'
                'type             TEXT,'
                'points           REAL,'
                'rating           INTEGER,'
                'tags             TEXT,'
                'PRIMARY KEY (name)'
                ')'
            )

            # Table for rating changes fetched from contest.ratingChanges
            # endpoint for every contest.
            await db.execute(
                'CREATE TABLE IF NOT EXISTS rating_change ('
                'contest_id           INTEGER NOT NULL,'
                'handle               TEXT NOT NULL,'
                'rank                 INTEGER,'
                'rating_update_time   INTEGER,'
                'old_rating           INTEGER,'
                'new_rating           INTEGER,'
                'UNIQUE (contest_id, handle)'
                ')'
            )
            await db.execute("""
                CREATE INDEX IF NOT EXISTS ix_rating_change_contest_id
                ON rating_change (contest_id)
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS ix_rating_change_handle
                ON rating_change (handle)
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS ix_rating_change_handle_time_rating
                ON rating_change (handle, rating_update_time, new_rating)
            """)

            # Table for problems fetched from contest.standings endpoint for
            # every contest. This is separate from table problem as it contains
            # the same problem twice if it appeared in both Div 1 and Div 2 of
            # some round.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS problem2 (
                    contest_id       INTEGER,
                    problemset_name  TEXT,
                    [index]          TEXT,
                    name             TEXT NOT NULL,
                    type             TEXT,
                    points           REAL,
                    rating           INTEGER,
                    tags             TEXT,
                    PRIMARY KEY (contest_id, [index])
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS ix_problem2_contest_id
                ON problem2 (contest_id)
            """)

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
        query = """
            INSERT INTO problem (
                contest_id, problemset_name, [index], name, type, points, rating, tags
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (name) DO UPDATE SET
                contest_id = excluded.contest_id,
                problemset_name = excluded.problemset_name,
                [index] = excluded.[index],
                type = excluded.type,
                points = excluded.points,
                rating = excluded.rating,
                tags = excluded.tags
        """
        return await self.database.executemany(
            query, list(map(self._squish_tags, problems))
        )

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

    async def problemset_empty(self) -> bool:
        return await self.database.fetchone('SELECT 1 FROM problem2') is None

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()

    async def get_problemset_from_contest(self, contest_id: int) -> list[cf.Problem]:
        return await self.fetch_problemset(contest_id)
