"""Rated virtual contests: each one, its members and their results, the
members' ratings, and each server's channel for them."""

from collections.abc import Collection, Mapping
from enum import IntEnum
from typing import Literal, NamedTuple, overload

from tle.util.db.user._base import Repository, UserDbError, row_as

DEFAULT_VC_RATING = 1500


class RatedVC(IntEnum):
    ONGOING = 0
    FINISHED = 1


class RatedVcLeave(IntEnum):
    """What leaving a rated vc did."""

    FREE = 0  # before its first standings: taken out, so it doesn't rate them
    LATE = 1  # after them: kept, and rated on what they had sent by then
    ALREADY_LEFT = 2
    NOT_IN = 3  # not in it, or it isn't ongoing


class ResultsPost(IntEnum):
    """How far the post of a finished rated vc's results got. A rated vc that
    runs has none (NULL).
    """

    NOT_STARTED = 0
    STARTED = 1
    DONE = 2


class RatedVcBusyError(UserDbError):
    """Members already in an ongoing rated virtual contest."""

    def __init__(self, user_ids: list[int]) -> None:
        names = ', '.join(map(str, user_ids))
        super().__init__(f'Already in a rated virtual contest: {names}')
        self.user_ids = user_ids


# A member's latest rating in rated vcs, for a query that names the member
# u.user_id; NULL if they have none.
_LATEST_VC_RATING = """
    (SELECT r.rating FROM rated_vc_users AS r
     WHERE r.user_id = u.user_id AND r.rating IS NOT NULL
     ORDER BY r.vc_id DESC LIMIT 1)
"""


class RatedVcRow(NamedTuple):
    """A rated vc, every column of rated_vcs. The bot always stores its start
    and finish time. ``status`` is a ``RatedVC`` and ``results_post`` a
    ``ResultsPost``, None while it runs. The bot always stores its server.
    """

    id: int
    contest_id: int
    start_time: float
    finish_time: float
    status: int
    guild_id: int
    results_post: int | None
    standings_message_id: int | None
    results_channel_id: int | None
    results_parts: str | None


class RatedVcMember(NamedTuple):
    """A member of a rated vc, and when they left it after its first
    standings, or None.
    """

    user_id: int
    left_at: float | None


class RatedVcResult(NamedTuple):
    """A rated member's result: their handle in the vc's server (None if they
    have none there), the rating it gave them, and their rating before it
    (None before their first).
    """

    user_id: int
    handle: str | None
    new_rating: int
    old_rating: int | None


class VcRatingPoint(NamedTuple):
    """The rating a rated vc gave a member."""

    vc_id: int
    rating: int


class RatedVcRepo(Repository):
    async def create_rated_vc(
        self,
        contest_id: int,
        start_time: float,
        finish_time: float,
        guild_id: int,
        user_ids: Collection[int],
    ) -> int:
        """Store an ongoing rated vc of the members ``user_ids``; its id.

        Members already in an ongoing one raise ``RatedVcBusyError``, and
        nothing is stored. ``user_ids`` must name each member once.

        They are looked for before anything is written, so that a refusal
        leaves nothing behind even inside a caller's transaction: the
        database's own refusal (see migration 3) would undo only the member
        it refused.
        """
        ids = list(user_ids)
        if not ids:
            raise ValueError('A rated vc needs members')
        if len(set(ids)) != len(ids):
            raise ValueError(f'A member is named twice: {ids}')
        busy_query = f"""
            SELECT DISTINCT u.user_id
            FROM rated_vc_users AS u JOIN rated_vcs AS v ON v.id = u.vc_id
            WHERE v.status = ? AND u.user_id IN ({', '.join('?' * len(ids))})
        """
        query = """
            INSERT INTO rated_vcs (
                contest_id, start_time, finish_time, status, guild_id
            ) VALUES (?, ?, ?, ?, ?)
        """
        async with self.transaction() as db:
            busy = {
                row.user_id
                for row in await db.fetchall(busy_query, (RatedVC.ONGOING, *ids))
            }
            if busy:
                raise RatedVcBusyError([user_id for user_id in ids if user_id in busy])
            result = await db.execute(
                query, (contest_id, start_time, finish_time, RatedVC.ONGOING, guild_id)
            )
            vc_id = result.lastrowid
            assert vc_id is not None
            await db.executemany(
                'INSERT INTO rated_vc_users (vc_id, user_id) VALUES (?, ?)',
                [(vc_id, user_id) for user_id in ids],
            )
            return vc_id

    async def get_rated_vc(self, vc_id: int) -> RatedVcRow | None:
        query = 'SELECT * FROM rated_vcs WHERE id = ? '
        row = await self.database.fetchone(query, (vc_id,))
        return None if row is None else row_as(RatedVcRow, row)

    async def get_ongoing_rated_vc_ids(self) -> list[int]:
        query = 'SELECT id FROM rated_vcs WHERE status = ? '
        vcs = await self.database.fetchall(query, (RatedVC.ONGOING,))
        return [vc.id for vc in vcs]

    async def get_rated_vc_members(self, vc_id: int) -> list[RatedVcMember]:
        """Each member of rated vc ``vc_id``: their id, and when they left it
        after its first standings, or None.
        """
        query = 'SELECT user_id, left_at FROM rated_vc_users WHERE vc_id = ? '
        rows = await self.database.fetchall(query, (vc_id,))
        return [row_as(RatedVcMember, row) for row in rows]

    async def get_rated_vc_user_ids(self, vc_id: int) -> list[int]:
        query = 'SELECT user_id FROM rated_vc_users WHERE vc_id = ? '
        users = await self.database.fetchall(query, (vc_id,))
        return [user.user_id for user in users]

    async def finish_rated_vc(
        self, vc_id: int, *, results_post: ResultsPost = ResultsPost.DONE
    ) -> None:
        """Mark rated vc ``vc_id`` finished, with its results posted unless
        ``results_post`` says otherwise.
        """
        query = 'UPDATE rated_vcs SET status = ?, results_post = ? WHERE id = ? '
        await self.database.execute(query, (RatedVC.FINISHED, results_post, vc_id))

    async def get_unposted_rated_vc_ids(self) -> list[int]:
        """The finished rated vcs whose results aren't posted yet."""
        # Said as the index of migration 5 says it, or SQLite won't use it;
        # sorted here, as ORDER BY id would read the whole table.
        query = 'SELECT id FROM rated_vcs WHERE results_post < 2'
        return sorted(row.id for row in await self.database.fetchall(query))

    async def start_rated_vc_results_post(
        self, vc_id: int, channel_id: int, parts: str
    ) -> None:
        """Mark the post of rated vc ``vc_id``'s results started, in the channel
        ``channel_id``, with its ``parts`` as JSON, for a retry to send again.
        """
        query = """
            UPDATE rated_vcs
            SET results_post = ?, results_channel_id = ?, results_parts = ?
            WHERE id = ?
        """
        await self.database.execute(
            query, (ResultsPost.STARTED, channel_id, parts, vc_id)
        )

    async def set_rated_vc_results_post(self, vc_id: int, state: ResultsPost) -> None:
        query = 'UPDATE rated_vcs SET results_post = ? WHERE id = ?'
        await self.database.execute(query, (state, vc_id))

    async def set_rated_vc_standings_message(self, vc_id: int, message_id: int) -> None:
        query = 'UPDATE rated_vcs SET standings_message_id = ? WHERE id = ?'
        await self.database.execute(query, (message_id, vc_id))

    async def get_rated_vc_results(self, vc_id: int) -> list[RatedVcResult]:
        """Each rated member of rated vc ``vc_id``, by id: their handle in its
        server (None if they have none there), the rating it gave them, and
        their rating before it (None before their first).

        The rating before is that of their latest rated vc before this one,
        so that a later one, finished since, doesn't change it.
        """
        query = """
            SELECT
                u.user_id,
                h.handle,
                u.rating AS new_rating,
                (SELECT r.rating FROM rated_vc_users AS r
                 WHERE r.user_id = u.user_id AND r.rating IS NOT NULL
                     AND r.vc_id < u.vc_id
                 ORDER BY r.vc_id DESC LIMIT 1) AS old_rating
            FROM rated_vc_users AS u
            JOIN rated_vcs AS v ON v.id = u.vc_id
            LEFT JOIN user_handle AS h
                ON h.user_id = u.user_id AND h.guild_id = v.guild_id
            WHERE u.vc_id = ? AND u.rating IS NOT NULL
            ORDER BY u.user_id
        """
        rows = await self.database.fetchall(query, (vc_id,))
        return [row_as(RatedVcResult, row) for row in rows]

    async def update_vc_rating(self, vc_id: int, user_id: int, rating: int) -> None:
        query = """
            INSERT INTO rated_vc_users (vc_id, user_id, rating)
            VALUES (?, ?, ?)
            ON CONFLICT (vc_id, user_id) DO UPDATE SET rating = excluded.rating
        """
        await self.database.execute(query, (vc_id, user_id, rating))

    async def record_rated_vc_results(
        self,
        vc_id: int,
        deltas: Mapping[int, int | None],
        *,
        post: bool = True,
        finished_at: float | None = None,
    ) -> dict[int, tuple[int, int]]:
        """Finish rated vc ``vc_id``, in one transaction: each member in
        ``deltas`` gets their new rating, those whose delta is None, who didn't
        take part, are removed from it, and it is marked finished, with its
        results to post if ``post``. One that ends before its time, as all its
        members left, gets ``finished_at`` as its end: a retry of its results
        post looks for them from there.

        The members are those it has now: one taken out since ``deltas`` was
        reckoned stays out, and one already rated for it, by a finish tried
        before, keeps their rating. A vc that isn't ongoing is left as it is.
        Returns the (old, new) rating of each member rated now.
        """
        members_query = f"""
            SELECT u.user_id, u.rating, {_LATEST_VC_RATING} AS latest
            FROM rated_vc_users AS u
            WHERE u.vc_id = ?
        """
        rate_query = """
            UPDATE rated_vc_users SET rating = ?
            WHERE vc_id = ? AND user_id = ? AND rating IS NULL
        """
        changes: dict[int, tuple[int, int]] = {}
        removed: list[tuple[int, int]] = []
        async with self.transaction() as db:
            vc = await db.fetchone(
                'SELECT status FROM rated_vcs WHERE id = ?', (vc_id,)
            )
            if vc is None or vc.status != RatedVC.ONGOING:
                return changes
            members = {
                row.user_id: row for row in await db.fetchall(members_query, (vc_id,))
            }
            for user_id, delta in deltas.items():
                member = members.get(user_id)
                if member is None:
                    continue  # taken out since
                if member.rating is not None:
                    continue  # rated by a finish tried before
                if delta is None:
                    removed.append((vc_id, user_id))
                    continue
                # This vc's own rating is still NULL, so isn't the latest.
                old = DEFAULT_VC_RATING if member.latest is None else member.latest
                changes[user_id] = (old, old + delta)
            await db.executemany(
                'DELETE FROM rated_vc_users WHERE vc_id = ? AND user_id = ?', removed
            )
            rated = await db.executemany(
                rate_query,
                [(new, vc_id, user_id) for user_id, (_, new) in changes.items()],
            )
            # (Some Pythons give -1 for an executemany of nothing.)
            if changes and rated != len(changes):
                raise RuntimeError(f'Expected to rate {len(changes)}, rated {rated}')
            if finished_at is not None:
                await db.execute(
                    'UPDATE rated_vcs SET finish_time = ? WHERE id = ?',
                    (finished_at, vc_id),
                )
            await self.finish_rated_vc(
                vc_id,
                results_post=ResultsPost.NOT_STARTED if post else ResultsPost.DONE,
            )
        return changes

    async def get_vc_ratings_for_guild(
        self, guild_id: int
    ) -> list[tuple[int, str, int]]:
        """(member id, handle, rated vc rating) of each member of the server
        with a linked handle and a rating, in one query.
        """
        query = f"""
            SELECT u.user_id, u.handle, {_LATEST_VC_RATING} AS rating
            FROM user_handle AS u
            WHERE u.guild_id = ? AND u.active = 1
        """
        rows = await self.database.fetchall(query, (guild_id,))
        return [
            (row.user_id, row.handle, row.rating)
            for row in rows
            if row.rating is not None
        ]

    @overload
    async def get_vc_rating(
        self, user_id: int | None, default_if_not_exist: Literal[True] = True
    ) -> int: ...

    @overload
    async def get_vc_rating(
        self, user_id: int | None, default_if_not_exist: bool
    ) -> int | None: ...

    async def get_vc_rating(
        self, user_id: int | None, default_if_not_exist: bool = True
    ) -> int | None:
        """The member's latest rated VC rating. With none, or no member (None),
        the starting rating, or None if ``default_if_not_exist`` is False.
        """
        query = """
            SELECT
                MAX(vc_id) AS latest_vc_id,
                rating
            FROM rated_vc_users
            WHERE user_id = ? AND rating IS NOT NULL
        """
        row = await self.database.fetchone(query, (user_id,))
        rating = row.rating
        if rating is None:
            if default_if_not_exist:
                return DEFAULT_VC_RATING
            return None
        return int(rating)

    async def get_vc_rating_history(self, user_id: int) -> list[VcRatingPoint]:
        """The rating each rated vc gave the member."""
        query = """
            SELECT
                vc_id,
                rating
            FROM rated_vc_users
            WHERE user_id = ? AND rating IS NOT NULL
        """
        rows = await self.database.fetchall(query, (user_id,))
        return [row_as(VcRatingPoint, row) for row in rows]

    async def set_rated_vc_channel(self, guild_id: int, channel_id: int) -> None:
        query = """
            INSERT INTO rated_vc_settings (guild_id, channel_id) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET channel_id = excluded.channel_id
        """
        await self.database.execute(query, (guild_id, channel_id))

    async def get_rated_vc_channel(self, guild_id: int) -> int | None:
        query = 'SELECT channel_id FROM rated_vc_settings WHERE guild_id = ?'
        channel_id = await self.database.fetchone(query, (guild_id,))
        return channel_id[0] if channel_id else None

    async def leave_ongoing_rated_vc(self, user_id: int, guild_id: int) -> int:
        """Remove the member from the ongoing rated vc they are in, if it is
        one of the server ``guild_id``; 0 if they are in none of its.
        """
        query = """
            DELETE FROM rated_vc_users
            WHERE user_id = ? AND vc_id IN (
                SELECT id FROM rated_vcs WHERE status = ? AND guild_id = ?
            )
        """
        result = await self.database.execute(
            query, (user_id, RatedVC.ONGOING, guild_id)
        )
        return result.rowcount

    async def get_ongoing_rated_vc_of(self, user_id: int) -> RatedVcRow | None:
        """The ongoing rated vc the member is in, in any server, or None. A
        member is in one at most (see migration 3).
        """
        query = """
            SELECT v.* FROM rated_vc_users AS u JOIN rated_vcs AS v ON v.id = u.vc_id
            WHERE u.user_id = ? AND v.status = ?
        """
        row = await self.database.fetchone(query, (user_id, RatedVC.ONGOING))
        return None if row is None else row_as(RatedVcRow, row)

    async def leave_rated_vc(
        self, vc_id: int, user_id: int, *, now: float
    ) -> RatedVcLeave:
        """The member leaves the ongoing rated vc ``vc_id`` at ``now``: before
        its first standings, taken out, so that it doesn't rate them; after,
        kept, with when they left, so that it rates them on what they had sent
        by then. In one transaction, which every other task waits for, so that
        a standings post or a second leave meanwhile can't change what it
        finds.
        """
        member_query = """
            SELECT u.left_at, v.standings_message_id
            FROM rated_vc_users AS u JOIN rated_vcs AS v ON v.id = u.vc_id
            WHERE u.vc_id = ? AND u.user_id = ? AND v.status = ?
        """
        async with self.transaction() as db:
            member = await db.fetchone(member_query, (vc_id, user_id, RatedVC.ONGOING))
            if member is None:
                return RatedVcLeave.NOT_IN
            if member.left_at is not None:
                return RatedVcLeave.ALREADY_LEFT
            if member.standings_message_id is None:
                await db.execute(
                    'DELETE FROM rated_vc_users WHERE vc_id = ? AND user_id = ?',
                    (vc_id, user_id),
                )
                return RatedVcLeave.FREE
            await db.execute(
                'UPDATE rated_vc_users SET left_at = ? WHERE vc_id = ? AND user_id = ?',
                (now, vc_id, user_id),
            )
            return RatedVcLeave.LATE
