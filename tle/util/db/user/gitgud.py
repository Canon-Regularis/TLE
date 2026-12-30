"""Gitgud: the challenges each member was given, and their scores."""

from enum import IntEnum
from typing import Any, NamedTuple

from tle.util.db.user._base import Repository, _expect_one, row_as


class Gitgud(IntEnum):
    GOTGUD = 0
    GITGUD = 1
    NOGUD = 2
    FORCED_NOGUD = 3


class ActiveChallenge(NamedTuple):
    """A member's open gitgud challenge. ``guild_id`` is the server it was
    given in and ``handle`` the one it is judged with; both None for one given
    before migration 8. ``p_index`` is the problem's index, as text: its
    column is one of numbers, so an index such as 1 would come back as a
    number.
    """

    id: int
    issue_time: float
    problem_name: str
    contest_id: int
    p_index: str
    rating_delta: int
    guild_id: int | None
    handle: str | None


class Gudgitter(NamedTuple):
    """A member who was ever given a challenge, and their score."""

    user_id: int
    score: int


class GitlogEntry(NamedTuple):
    """A challenge, as the member's gitlog lists it. ``finish_time`` is None
    while it is open or after it was skipped; ``status`` is a ``Gitgud``.
    ``p_index`` is as in ``ActiveChallenge``.
    """

    issue_time: float
    finish_time: float | None
    problem_name: str
    contest_id: int
    p_index: str
    rating_delta: int
    status: int


class GitgudRepo(Repository):
    async def new_challenge(
        self,
        user_id: int,
        issue_time: float,
        prob: Any,
        delta: int,
        *,
        guild_id: int | None,
        handle: str | None,
    ) -> int:
        """Give the member a gitgud challenge, given in server ``guild_id`` and
        judged with ``handle``; 1, or 0 if they have one already. Both None
        make one as given before migration 8, as tests do.
        """
        query1 = """
            INSERT INTO challenge
            (
                user_id, issue_time, problem_name,
                contest_id, p_index, rating_delta, status, guild_id, handle
            )
            VALUES
            (?, ?, ?, ?, ?, ?, 1, ?, ?)
        """
        query2 = """
            INSERT OR IGNORE INTO user_challenge (
                user_id, score, num_completed, num_skipped
            )
            VALUES (?, 0, 0, 0)
        """
        query3 = """
            UPDATE user_challenge SET active_challenge_id = ?, issue_time = ?
            WHERE user_id = ? AND active_challenge_id IS NULL
        """
        async with self.transaction() as db:
            active = await db.fetchone(
                'SELECT active_challenge_id FROM user_challenge WHERE user_id = ?',
                (user_id,),
            )
            if active is not None and active.active_challenge_id is not None:
                return 0
            result = await db.execute(
                query1,
                (
                    user_id,
                    issue_time,
                    prob.name,
                    prob.contestId,
                    prob.index,
                    delta,
                    guild_id,
                    handle,
                ),
            )
            await db.execute(query2, (user_id,))
            _expect_one(
                await db.execute(query3, (result.lastrowid, issue_time, user_id))
            )
            return 1

    async def check_challenge(self, user_id: int) -> ActiveChallenge | None:
        async with self.transaction():  # both reads see the same data
            return await self._check_challenge(user_id)

    async def _check_challenge(self, user_id: int) -> ActiveChallenge | None:
        """The member's open challenge, or None: (id, issue_time, problem_name,
        contest_id, p_index, rating_delta, guild_id, handle), by name too. The
        server and handle are None for one given before migration 8.
        """
        query1 = """
            SELECT
                active_challenge_id,
                issue_time
            FROM user_challenge
            WHERE user_id = ?
        """
        active = await self.database.fetchone(query1, (user_id,))
        if active is None:
            return None
        query2 = """
            SELECT
                problem_name,
                contest_id,
                p_index,
                rating_delta,
                guild_id,
                handle
            FROM challenge
            WHERE id = ?
        """
        row = await self.database.fetchone(query2, (active.active_challenge_id,))
        if row is None:
            return None
        return row_as(
            ActiveChallenge,
            row,
            id=active.active_challenge_id,
            issue_time=active.issue_time,
            p_index=str(row.p_index),
        )

    async def get_gudgitters(self) -> list[Gudgitter]:
        query = """
            SELECT
                user_id,
                score
            FROM user_challenge
        """
        return [row_as(Gudgitter, row) for row in await self.database.fetchall(query)]

    async def howgud(self, user_id: int) -> list[int]:
        """The rating delta of each challenge the member completed."""
        query = """
            SELECT rating_delta FROM challenge
            WHERE user_id = ? AND finish_time IS NOT NULL
        """
        rows = await self.database.fetchall(query, (user_id,))
        return [row.rating_delta for row in rows]

    async def get_noguds(self, user_id: int) -> set[str]:
        query = """
            SELECT problem_name FROM challenge
            WHERE user_id = ? AND status = ?
        """
        return {
            name
            for (name,) in await self.database.fetchall(query, (user_id, Gitgud.NOGUD))
        }

    async def gitlog(self, user_id: int) -> list[GitlogEntry]:
        query = """
            SELECT
                issue_time,
                finish_time,
                problem_name,
                contest_id,
                p_index,
                rating_delta,
                status
            FROM challenge
            WHERE user_id = ? AND status != ?
            ORDER BY issue_time DESC
        """
        rows = await self.database.fetchall(query, (user_id, Gitgud.FORCED_NOGUD))
        return [row_as(GitlogEntry, row, p_index=str(row.p_index)) for row in rows]

    async def complete_challenge(
        self, user_id: int, challenge_id: int, finish_time: float, delta: int
    ) -> int:
        query1 = """
            UPDATE challenge SET finish_time = ?, status = ?
            WHERE id = ? AND status = ?
        """
        query2 = """
            UPDATE user_challenge SET
                score = score + ?, num_completed = num_completed + 1,
                active_challenge_id = NULL, issue_time = NULL
            WHERE user_id = ? AND active_challenge_id = ?
        """
        async with self.transaction() as db:
            if not await self._is_active_challenge(user_id, challenge_id):
                return 0
            _expect_one(
                await db.execute(
                    query1, (finish_time, Gitgud.GOTGUD, challenge_id, Gitgud.GITGUD)
                )
            )
            _expect_one(await db.execute(query2, (delta, user_id, challenge_id)))
            return 1

    async def _is_active_challenge(self, user_id: int, challenge_id: int) -> bool:
        """Whether ``challenge_id`` is the member's challenge, still open."""
        query = """
            SELECT 1 AS x
            FROM user_challenge AS u JOIN challenge AS c
                ON c.id = u.active_challenge_id
            WHERE u.user_id = ? AND u.active_challenge_id = ? AND c.status = ?
        """
        row = await self.database.fetchone(
            query, (user_id, challenge_id, Gitgud.GITGUD)
        )
        return row is not None

    async def skip_challenge(self, user_id: int, challenge_id: int, status: int) -> int:
        query1 = """
            UPDATE user_challenge SET active_challenge_id = NULL, issue_time = NULL
            WHERE user_id = ? AND active_challenge_id = ?
        """
        query2 = """
            UPDATE challenge
            SET status = ?
            WHERE id = ? AND status = ?
        """
        async with self.transaction() as db:
            if not await self._is_active_challenge(user_id, challenge_id):
                return 0
            _expect_one(await db.execute(query1, (user_id, challenge_id)))
            _expect_one(await db.execute(query2, (status, challenge_id, Gitgud.GITGUD)))
            return 1
