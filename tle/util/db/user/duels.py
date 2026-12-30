"""Duels: the challenges between members, their results, and each
duelist's rating."""

import sqlite3
import time
from enum import IntEnum
from typing import Any, NamedTuple

from tle.util.db import user_migrations
from tle.util.db.user._base import Repository, UserDbError, index_text, row_as

# How long a challenge to a duel waits to be accepted, in seconds.
DUEL_EXPIRY_TIME = 5 * 60


class Duel(IntEnum):
    PENDING = 0
    DECLINED = 1
    WITHDRAWN = 2
    EXPIRED = 3
    ONGOING = 4
    COMPLETE = 5
    INVALID = 6


class Winner(IntEnum):
    DRAW = 0
    CHALLENGER = 1
    CHALLENGEE = 2


class DuelType(IntEnum):
    UNOFFICIAL = 0
    OFFICIAL = 1


class DuelistBusyError(UserDbError):
    """A member already in a pending or ongoing duel."""

    def __init__(self, user_id: int) -> None:
        super().__init__(f'Member {user_id} is already in a duel.')
        self.user_id = user_id


# The rows of the duel table that DuelRepo reads, by what each query
# selects. A duel the bot stores always has its problem's name, and an
# ongoing or complete one its type and start time, a complete one also its
# finish time and winner: the fields below take those as given, though the
# columns allow NULL. ``p_index`` is the problem's index, as text (see
# ``index_text``).


class PendingChallenge(NamedTuple):
    """A challenge waiting to be accepted. ``guild_id`` is None for one from
    before migration 8; migration 4 gave every pending challenge an expiry.
    """

    id: int
    challenger: int
    problem_name: str
    contest_id: int | None
    p_index: str | None
    expires_at: float
    guild_id: int | None


class ChallengeReceived(NamedTuple):
    """A pending challenge, as the member challenged sees it."""

    id: int
    challenger: int


class ChallengeSent(NamedTuple):
    """A pending challenge, as the challenger sees it."""

    id: int
    challengee: int


class DrawableDuel(NamedTuple):
    """An ongoing duel, as a draw is offered or accepted in it."""

    id: int
    challenger: int
    challengee: int
    start_time: float
    type: DuelType
    draw_offered_by: int | None
    guild_id: int | None


class OngoingDuel(NamedTuple):
    """An ongoing duel, as it is completed or invalidated. Its handles are
    None for a duel from before migration 8.
    """

    id: int
    challenger: int
    challengee: int
    start_time: float
    problem_name: str
    contest_id: int | None
    p_index: str | None
    type: DuelType
    guild_id: int | None
    challenger_handle: str | None
    challengee_handle: str | None


class PendingExpiry(NamedTuple):
    """When a pending challenge expires."""

    id: int
    expires_at: float


class DuelWin(NamedTuple):
    """A complete duel that a member won."""

    start_time: float
    finish_time: float
    problem_name: str
    challenger: int
    challengee: int
    contest_id: int | None
    p_index: str | None


class FinishedDuel(NamedTuple):
    """A complete duel. ``winner`` is a ``Winner``."""

    id: int
    start_time: float
    finish_time: float
    problem_name: str
    challenger: int
    challengee: int
    winner: int
    contest_id: int | None
    p_index: str | None


class RecentDuel(NamedTuple):
    """A complete duel, without its problem's contest and index."""

    id: int
    start_time: float
    finish_time: float
    problem_name: str
    challenger: int
    challengee: int
    winner: int


class OngoingDuelLine(NamedTuple):
    """An ongoing duel, as ``;duel ongoing`` lists it."""

    start_time: float
    problem_name: str
    challenger: int
    challengee: int
    contest_id: int | None
    p_index: str | None


class Duelist(NamedTuple):
    user_id: int
    rating: int


class OfficialDuelResult(NamedTuple):
    """A complete official duel. ``winner`` is a ``Winner``."""

    challenger: int
    challengee: int
    winner: int
    finish_time: float


class DuelRepo(Repository):
    async def check_duel_challenge(self, userid: int) -> int | None:
        """The id of the pending or ongoing duel ``userid`` is in; None if
        they are in none.
        """
        query = """
            SELECT id FROM duel
            WHERE
                (challengee = ? OR challenger = ?)
                AND (status == ? OR status == ?)
        """
        row = await self.database.fetchone(
            query, (userid, userid, Duel.ONGOING, Duel.PENDING)
        )
        return None if row is None else int(row.id)

    async def check_duel_accept(self, challengee: int) -> PendingChallenge | None:
        query = """
            SELECT
                id, challenger, problem_name, contest_id, p_index, expires_at,
                guild_id
            FROM duel
            WHERE challengee = ? AND status == ?
        """
        row = await self.database.fetchone(query, (challengee, Duel.PENDING))
        if row is None:
            return None
        return row_as(PendingChallenge, row, p_index=index_text(row.p_index))

    async def check_duel_decline(self, challengee: int) -> ChallengeReceived | None:
        query = """
            SELECT id, challenger FROM duel
            WHERE challengee = ? AND status == ?
        """
        row = await self.database.fetchone(query, (challengee, Duel.PENDING))
        return None if row is None else row_as(ChallengeReceived, row)

    async def check_duel_withdraw(self, challenger: int) -> ChallengeSent | None:
        query = """
            SELECT id, challengee FROM duel
            WHERE challenger = ? AND status == ?
        """
        row = await self.database.fetchone(query, (challenger, Duel.PENDING))
        return None if row is None else row_as(ChallengeSent, row)

    async def check_duel_draw(self, userid: int) -> DrawableDuel | None:
        query = """
            SELECT
                id, challenger, challengee, start_time, type, draw_offered_by,
                guild_id
            FROM duel
            WHERE (challenger = ? OR challengee = ?) AND status == ?
        """
        row = await self.database.fetchone(query, (userid, userid, Duel.ONGOING))
        if row is None:
            return None
        return row_as(DrawableDuel, row, type=DuelType(row.type))

    async def check_duel_complete(self, userid: int) -> OngoingDuel | None:
        query = """
            SELECT
                id, challenger, challengee, start_time, problem_name,
                contest_id, p_index, type, guild_id, challenger_handle,
                challengee_handle
            FROM duel
            WHERE (challenger = ? OR challengee = ?) AND status == ?
        """
        row = await self.database.fetchone(query, (userid, userid, Duel.ONGOING))
        if row is None:
            return None
        return row_as(
            OngoingDuel,
            row,
            p_index=index_text(row.p_index),
            type=DuelType(row.type),
        )

    async def create_duel(
        self,
        challenger: int,
        challengee: int,
        issue_time: float,
        prob: Any,
        dtype: int,
        *,
        guild_id: int | None,
        challenger_handle: str | None,
        challengee_handle: str | None,
    ) -> int:
        """Store a pending duel, which expires DUEL_EXPIRY_TIME after
        ``issue_time``; its id. It was given in server ``guild_id``, and is
        judged with the two handles; all None make one as given before
        migration 8, as tests do.

        A member already in a pending or ongoing duel, the challenger first,
        raises ``DuelistBusyError``, and nothing is stored. The database
        refuses the duel (see migration 3); this finds whom it refused for.
        """
        query = """
            INSERT INTO duel (
                challenger, challengee, issue_time, problem_name, contest_id,
                p_index, status, type, expires_at, guild_id, challenger_handle,
                challengee_handle
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (
            challenger,
            challengee,
            issue_time,
            prob.name,
            prob.contestId,
            prob.index,
            Duel.PENDING,
            dtype,
            issue_time + DUEL_EXPIRY_TIME,
            guild_id,
            challenger_handle,
            challengee_handle,
        )
        async with self.transaction() as db:
            try:
                result = await db.execute(query, params)
            except sqlite3.IntegrityError as error:
                if user_migrations.DUEL_BUSY not in str(error):
                    raise
                for user_id in (challenger, challengee):
                    if await self.check_duel_challenge(user_id) is not None:
                        raise DuelistBusyError(user_id) from error
                raise
            assert result.lastrowid is not None
            return result.lastrowid

    async def get_pending_duels(self) -> list[PendingExpiry]:
        """Every pending challenge: (id, expires_at)."""
        # status = 0, as the index of pending duels (migration 4) says: SQLite
        # then reads that small index rather than the whole table.
        query = 'SELECT id, expires_at FROM duel WHERE status = 0'
        return [
            row_as(PendingExpiry, row) for row in await self.database.fetchall(query)
        ]

    async def offer_draw(self, duelid: int, user_id: int) -> int:
        """Record that ``user_id`` offers a draw in ongoing duel ``duelid``;
        0 if it isn't ongoing, or a draw is offered already.
        """
        query = """
            UPDATE duel SET draw_offered_by = ?
            WHERE id = ? AND status = ? AND draw_offered_by IS NULL
        """
        result = await self.database.execute(query, (user_id, duelid, Duel.ONGOING))
        return result.rowcount

    async def cancel_duel(
        self, duelid: int, status: int, finished_at: float | None = None
    ) -> int:
        """End the pending duel ``duelid`` with ``status``: declined, withdrawn
        or expired. Its ``finish_time`` is ``finished_at``, or now, which
        last_unaccepted_challenge reads. The number of duels ended, 0 or 1.
        """
        if finished_at is None:
            finished_at = time.time()
        query = """
            UPDATE duel SET status = ?, finish_time = ? WHERE id = ? AND status = ?
        """
        result = await self.database.execute(
            query, (status, finished_at, duelid, Duel.PENDING)
        )
        return result.rowcount

    async def last_unaccepted_challenge(
        self, challenger: int, challengee: int
    ) -> float | None:
        """When the last challenge from ``challenger`` to ``challengee`` that
        was declined, withdrawn or expired ended; None if none did since
        cancel_duel began keeping the time.
        """
        query = """
            SELECT MAX(finish_time) AS ended FROM duel
            WHERE challenger = ? AND challengee = ? AND status IN (?, ?, ?)
        """
        row = await self.database.fetchone(
            query,
            (challenger, challengee, Duel.DECLINED, Duel.WITHDRAWN, Duel.EXPIRED),
        )
        return None if row is None else row.ended

    async def invalidate_duel(self, duelid: int) -> int:
        query = """
            UPDATE duel SET status = ?
            WHERE id = ? AND status = ?
        """
        result = await self.database.execute(
            query, (Duel.INVALID, duelid, Duel.ONGOING)
        )
        return result.rowcount

    async def start_duel(self, duelid: int, start_time: float) -> int:
        query = """
            UPDATE duel SET start_time = ?, status = ?
            WHERE id = ? AND status = ?
        """
        result = await self.database.execute(
            query, (start_time, Duel.ONGOING, duelid, Duel.PENDING)
        )
        return result.rowcount

    async def complete_duel(
        self,
        duelid: int,
        winner: int,
        finish_time: float,
        winner_id: int = -1,
        loser_id: int = -1,
        delta: int = 0,
        dtype: int = DuelType.OFFICIAL,
    ) -> int:
        """End an ongoing duel and, if official, change both ratings by
        ``delta``, all in one transaction; 0 if the duel isn't ongoing.
        """
        query = """
            UPDATE duel SET status = ?, finish_time = ?, winner = ?
            WHERE id = ? AND status = ?
        """
        async with self.transaction() as db:
            result = await db.execute(
                query, (Duel.COMPLETE, finish_time, winner, duelid, Duel.ONGOING)
            )
            if result.rowcount != 1:
                return 0  # nothing was changed
            if dtype == DuelType.OFFICIAL:
                await self.update_duel_rating(winner_id, +delta)
                await self.update_duel_rating(loser_id, -delta)
            return 1

    async def update_duel_rating(self, userid: int, delta: int) -> int:
        """A step of a transaction, such as ``complete_duel``'s: it never
        commits, and outside a transaction it refuses.
        """
        if not self.database.in_transaction():
            raise RuntimeError('update_duel_rating is a step of a transaction')
        query = """
            UPDATE duelist SET rating = rating + ? WHERE user_id = ?
        """
        result = await self.database.execute(query, (delta, userid))
        return result.rowcount

    async def get_duel_wins(self, userid: int) -> list[DuelWin]:
        query = """
            SELECT
                start_time, finish_time, problem_name, challenger, challengee,
                contest_id, p_index
            FROM duel
            WHERE (
                (challenger = ? AND winner == ?)
                OR (challengee = ? AND winner == ?)
            ) AND status = ?
        """
        rows = await self.database.fetchall(
            query, (userid, Winner.CHALLENGER, userid, Winner.CHALLENGEE, Duel.COMPLETE)
        )
        return [row_as(DuelWin, row, p_index=index_text(row.p_index)) for row in rows]

    async def get_duels(self, userid: int) -> list[FinishedDuel]:
        query = """
            SELECT
                id, start_time, finish_time, problem_name, challenger,
                challengee, winner, contest_id, p_index
            FROM duel
            WHERE (challengee = ? OR challenger = ?) AND status == ?
            ORDER BY start_time DESC
        """
        rows = await self.database.fetchall(query, (userid, userid, Duel.COMPLETE))
        return [_finished(row) for row in rows]

    async def get_duel_problem_names(self, userid: int) -> list[str]:
        query = """
            SELECT problem_name
            FROM duel
            WHERE
                (challengee = ? OR challenger = ?)
                AND (status == ? OR status == ?)
        """
        rows = await self.database.fetchall(
            query, (userid, userid, Duel.COMPLETE, Duel.INVALID)
        )
        return [row.problem_name for row in rows]

    async def get_pair_duels(self, userid1: int, userid2: int) -> list[FinishedDuel]:
        query = """
            SELECT
                id, start_time, finish_time, problem_name, challenger,
                challengee, winner, contest_id, p_index
            FROM duel
            WHERE (
                (challenger = ? AND challengee = ?)
                OR (challenger = ? AND challengee = ?)
            ) AND status == ?
            ORDER BY start_time DESC
        """
        rows = await self.database.fetchall(
            query, (userid1, userid2, userid2, userid1, Duel.COMPLETE)
        )
        return [_finished(row) for row in rows]

    async def get_recent_duels(self) -> list[RecentDuel]:
        query = """
            SELECT
                id, start_time, finish_time, problem_name, challenger,
                challengee, winner
            FROM duel
            WHERE status == ?
            ORDER BY start_time DESC
            LIMIT 7
        """
        rows = await self.database.fetchall(query, (Duel.COMPLETE,))
        return [row_as(RecentDuel, row) for row in rows]

    async def get_ongoing_duels(self) -> list[OngoingDuelLine]:
        query = """
            SELECT
                start_time, problem_name, challenger, challengee, contest_id,
                p_index
            FROM duel
            WHERE status == ? ORDER BY start_time DESC
        """
        rows = await self.database.fetchall(query, (Duel.ONGOING,))
        return [
            row_as(OngoingDuelLine, row, p_index=index_text(row.p_index))
            for row in rows
        ]

    async def get_num_duel_completed(self, userid: int) -> int:
        query = """
            SELECT COUNT(*) AS cnt
            FROM duel
            WHERE (challengee = ? OR challenger = ?) AND status == ?
        """
        return int(
            (await self.database.fetchone(query, (userid, userid, Duel.COMPLETE)))[0]
        )

    async def get_num_duel_draws(self, userid: int) -> int:
        query = """
            SELECT COUNT(*) AS cnt
            FROM duel
            WHERE (challengee = ? OR challenger = ?) AND winner == ?
        """
        return int(
            (await self.database.fetchone(query, (userid, userid, Winner.DRAW)))[0]
        )

    async def get_num_duel_losses(self, userid: int) -> int:
        query = """
            SELECT COUNT(*) AS cnt
            FROM duel
            WHERE (
                (challengee = ? AND winner == ?)
                OR (challenger = ? AND winner == ?)
            ) AND status = ?
        """
        row = await self.database.fetchone(
            query,
            (userid, Winner.CHALLENGER, userid, Winner.CHALLENGEE, Duel.COMPLETE),
        )
        return int(row[0])

    async def get_num_duel_declined(self, userid: int) -> int:
        query = """
            SELECT COUNT(*) AS cnt
            FROM duel
            WHERE challengee = ? AND status == ?
        """
        return int((await self.database.fetchone(query, (userid, Duel.DECLINED)))[0])

    async def get_num_duel_rdeclined(self, userid: int) -> int:
        query = """
            SELECT COUNT(*) AS cnt
            FROM duel
            WHERE challenger = ? AND status == ?
        """
        return int((await self.database.fetchone(query, (userid, Duel.DECLINED)))[0])

    async def get_duel_rating(self, userid: int) -> int:
        query = """
            SELECT rating
            FROM duelist
            WHERE user_id = ?
        """
        return int((await self.database.fetchone(query, (userid,)))[0])

    async def is_duelist(self, userid: int) -> bool:
        query = """
            SELECT 1 AS x
            FROM duelist
            WHERE user_id = ?
        """
        return await self.database.fetchone(query, (userid,)) is not None

    async def register_duelist(self, userid: int) -> int:
        query = """
            INSERT OR IGNORE INTO duelist (user_id, rating)
            VALUES (?, 1500)
        """
        result = await self.database.execute(query, (userid,))
        return result.rowcount

    async def get_duelists(self) -> list[Duelist]:
        query = """
            SELECT user_id, rating
            FROM duelist
            ORDER BY rating DESC
        """
        return [row_as(Duelist, row) for row in await self.database.fetchall(query)]

    async def get_ranked_duelists(
        self, guild_id: int
    ) -> list[tuple[int, int, str | None]]:
        """(member id, duel rating, handle in the server or None) of each
        duelist with a completed duel, best rated first, in one query.
        """
        query = """
            SELECT d.user_id, d.rating, h.handle
            FROM duelist AS d
            LEFT JOIN user_handle AS h
                ON h.user_id = d.user_id AND h.guild_id = ?
            WHERE EXISTS (
                SELECT 1 FROM duel
                WHERE status = ? AND (challenger = d.user_id OR challengee = d.user_id)
            )
            ORDER BY d.rating DESC
        """
        rows = await self.database.fetchall(query, (guild_id, Duel.COMPLETE))
        return [(row.user_id, row.rating, row.handle) for row in rows]

    async def get_complete_official_duels(self) -> list[OfficialDuelResult]:
        query = """
            SELECT challenger, challengee, winner, finish_time
            FROM duel
            WHERE
                status=? AND type=?
            ORDER BY finish_time ASC
        """
        rows = await self.database.fetchall(query, (Duel.COMPLETE, DuelType.OFFICIAL))
        return [row_as(OfficialDuelResult, row) for row in rows]


def _finished(row: Any) -> FinishedDuel:
    return row_as(FinishedDuel, row, p_index=index_text(row.p_index))
