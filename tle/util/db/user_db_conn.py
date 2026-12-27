import dataclasses
import sqlite3
import time
from collections import namedtuple
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Literal, cast, overload

from discord.ext import commands

from tle.kcpc.core.db import Database, ExecResult
from tle.kcpc.core.migrations import open_database
from tle.util import codeforces_api as cf
from tle.util.db import user_migrations

DEFAULT_VC_RATING = 1500
# How long a challenge to a duel waits to be accepted, in seconds.
DUEL_EXPIRY_TIME = 5 * 60


class Gitgud(IntEnum):
    GOTGUD = 0
    GITGUD = 1
    NOGUD = 2
    FORCED_NOGUD = 3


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


class UserDbError(commands.CommandError):
    pass


class DatabaseDisabledError(UserDbError):
    pass


class UniqueConstraintFailed(UserDbError):
    """A handle that another member of the server has linked."""

    def __init__(self, handle: str) -> None:
        super().__init__(f'The handle {handle!r} is linked to another member.')
        self.handle = handle


class TooManyInactiveError(UserDbError):
    """A status update that would mark too many of a server's handles inactive
    at once (see ``too_many_inactive``); nothing was changed.
    """

    def __init__(self, count: int, active: int) -> None:
        super().__init__(f'{count} of the {active} active handles would go inactive.')
        self.count = count
        self.active = active


# Fewer handles than this may always go inactive at once.
MASS_INACTIVE_MIN = 10


def too_many_inactive(count: int, active: int) -> bool:
    """Whether marking ``count`` of a server's ``active`` handles inactive at
    once is too many to trust: at least ``MASS_INACTIVE_MIN``, and more than
    half. A member list that only partly loaded looks like that.
    """
    return count >= MASS_INACTIVE_MIN and count * 2 > active


@dataclasses.dataclass(frozen=True)
class StatusChange:
    """What a status update changed: handles ``activated`` and
    ``deactivated``, and how many are ``active`` after it.
    """

    activated: int
    deactivated: int
    active: int


# A member's open gitgud challenge. ``guild_id`` is the server it was given
# in and ``handle`` the one it is judged with; both None for one given before
# migration 8. ``p_index`` is the problem's index, as text: its column is one
# of numbers, so an index such as 1 would come back as a number.
ActiveChallenge = namedtuple(
    'ActiveChallenge',
    'id issue_time problem_name contest_id p_index rating_delta guild_id handle',
)


class DuelistBusyError(UserDbError):
    """A member already in a pending or ongoing duel."""

    def __init__(self, user_id: int) -> None:
        super().__init__(f'Member {user_id} is already in a duel.')
        self.user_id = user_id


class RatedVcBusyError(UserDbError):
    """Members already in an ongoing rated virtual contest."""

    def __init__(self, user_ids: list[str]) -> None:
        super().__init__(f'Already in a rated virtual contest: {", ".join(user_ids)}')
        self.user_ids = user_ids


# How far back the limit on ;handle refer counts a member's referrals.
REFERRAL_WINDOW = 24 * 60 * 60


@dataclasses.dataclass(frozen=True)
class ReferralClaim:
    """A referral that ``claim_referral`` recorded, as ``referral_id``; or,
    with ``referral_id`` None, one it refused because the limit is reached,
    and when the referrer may refer again, as ``free_at``.
    """

    referral_id: int | None
    free_at: float | None


@dataclasses.dataclass(frozen=True)
class Referral:
    """``referrer_id`` made ``target_id`` trusted at ``referred_at``."""

    referrer_id: int
    target_id: int
    referred_at: float


def _referral(row: Any) -> Referral:
    return Referral(int(row.referrer_id), int(row.target_id), float(row.referred_at))


_CF_USER_UPSERT = """
    INSERT INTO cf_user_cache
    (
        handle, first_name, last_name, country, city, organization,
        contribution, rating, maxRating, last_online_time,
        registration_time, friend_of_count, title_photo)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (handle) DO UPDATE SET
        first_name = excluded.first_name,
        last_name = excluded.last_name,
        country = excluded.country,
        city = excluded.city,
        organization = excluded.organization,
        contribution = excluded.contribution,
        rating = excluded.rating,
        maxRating = excluded.maxRating,
        last_online_time = excluded.last_online_time,
        registration_time = excluded.registration_time,
        friend_of_count = excluded.friend_of_count,
        title_photo = excluded.title_photo
"""

# A member's latest rating in rated vcs, for a query that names the member
# u.user_id; NULL if they have none.
_LATEST_VC_RATING = """
    (SELECT r.rating FROM rated_vc_users AS r
     WHERE r.user_id = u.user_id AND r.rating IS NOT NULL
     ORDER BY r.vc_id DESC LIMIT 1)
"""


def _expect_one(result: ExecResult) -> None:
    """A statement that the transaction's own check guarantees changes one row;
    otherwise the transaction is rolled back.
    """
    if result.rowcount != 1:
        raise RuntimeError(f'Expected to change 1 row, changed {result.rowcount}')


def namedtuple_factory(cursor: Any, row: tuple[Any, ...]) -> Any:
    """Returns sqlite rows as named tuples."""
    fields = [col[0] for col in cursor.description]
    for f in fields:
        if not f.isidentifier():
            raise ValueError(f'Column name {f!r} is not a valid identifier')
    Row = namedtuple('Row', fields)  # type: ignore[misc]  # its fields are known only at runtime
    return Row(*row)


def _guild_id_from_text(value: object) -> int | None:
    """Returns the guild id that value holds as str(int) text, else None."""
    if not isinstance(value, str):
        return None
    try:
        guild_id = int(value)
    except ValueError:
        return None
    return guild_id if str(guild_id) == value else None


class _NamedRowDatabase(Database):
    """The user database's connection, as the type checker sees it. Its rows
    are named tuples of each query's columns (``namedtuple_factory``), with
    no type to check their fields against, so they are ``Any``.
    """

    if TYPE_CHECKING:

        async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Any: ...

        async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]: ...


class UserDbConn:
    """The bot's data about members and servers, in one SQLite file.

    Each method is atomic: a change of several statements, with the check it
    depends on, runs in one transaction. ``transaction()`` groups several
    calls into one.
    """

    def __init__(self, dbfile: str) -> None:
        self.db_file = dbfile
        self._db: Database | None = None

    @property
    def database(self) -> _NamedRowDatabase:
        assert self._db is not None, 'Database not connected. Call connect() first.'
        return cast(_NamedRowDatabase, self._db)  # whose rows are named tuples

    def transaction(self) -> AbstractAsyncContextManager[_NamedRowDatabase]:
        """One transaction for the calls in the block: all of them or none.

        Every other task waits meanwhile, so keep Discord and Codeforces out
        of it, and never await a task that uses the database (see
        ``Database.transaction``).
        """
        return cast(
            AbstractAsyncContextManager[_NamedRowDatabase],
            self.database.transaction(),  # which gives the database itself
        )

    async def connect(self) -> None:
        """Open the database, bringing its schema up to date first (see
        ``user_migrations``); an upgrade backs the file up next to itself.
        """
        self._db = await open_database(
            self.db_file,
            user_migrations.MIGRATIONS,
            name='TLE user database',
            synchronous='NORMAL',
            foreign_keys=False,
            row_factory=namedtuple_factory,
        )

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

    async def check_challenge(self, user_id: int) -> Any:
        async with self.transaction():  # both reads see the same data
            return await self._check_challenge(user_id)

    async def _check_challenge(self, user_id: int) -> Any:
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
        res = await self.database.fetchone(query1, (user_id,))
        if res is None:
            return None
        c_id, issue_time = res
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
        res = await self.database.fetchone(query2, (c_id,))
        if res is None:
            return None
        name, contest_id, index, delta, guild_id, handle = res
        return ActiveChallenge(
            c_id,
            issue_time,
            name,
            contest_id,
            None if index is None else str(index),
            delta,
            guild_id,
            handle,
        )

    async def get_gudgitters(self) -> list[Any]:
        query = """
            SELECT
                user_id,
                score
            FROM user_challenge
        """
        return await self.database.fetchall(query)

    async def howgud(self, user_id: int) -> list[Any]:
        query = """
            SELECT rating_delta FROM challenge
            WHERE user_id = ? AND finish_time IS NOT NULL
        """
        return await self.database.fetchall(query, (user_id,))

    async def get_noguds(self, user_id: int) -> set[str]:
        query = """
            SELECT problem_name FROM challenge
            WHERE user_id = ? AND status = ?
        """
        return {
            name
            for (name,) in await self.database.fetchall(query, (user_id, Gitgud.NOGUD))
        }

    async def gitlog(self, user_id: int) -> list[Any]:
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
        return await self.database.fetchall(query, (user_id, Gitgud.FORCED_NOGUD))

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

    async def cache_cf_user(self, user: Any) -> int:
        result = await self.database.execute(_CF_USER_UPSERT, user)
        return result.rowcount

    async def cache_cf_users(self, users: Iterable[Any]) -> int:
        """Cache each of ``users``, in one statement; the rows changed."""
        return await self.database.executemany(_CF_USER_UPSERT, users)

    async def fetch_cf_user(self, handle: str) -> Any:
        query = """
            SELECT
                handle, first_name, last_name, country, city, organization,
                contribution, rating, maxRating, last_online_time,
                registration_time, friend_of_count, title_photo
            FROM cf_user_cache
            WHERE UPPER(handle) = UPPER(?)
        """
        user = await self.database.fetchone(query, (handle,))
        return cf.fix_urls(cf.User._make(user)) if user else None

    async def set_handle(self, user_id: int, guild_id: int, handle: str) -> int:
        """Link ``handle`` to the member, in place of any handle they had.

        A handle that another member of the server has linked raises
        ``UniqueConstraintFailed``, and changes nothing.
        """
        query = """
            INSERT INTO user_handle (user_id, guild_id, handle, active)
            VALUES (?, ?, ?, 1)
            ON CONFLICT (user_id, guild_id)
            DO UPDATE SET handle = excluded.handle, active = 1
        """
        try:
            result = await self.database.execute(query, (user_id, guild_id, handle))
        except sqlite3.IntegrityError as error:
            # The other unique key: the server's handles.
            if 'user_handle.guild_id, user_handle.handle' not in str(error):
                raise
            raise UniqueConstraintFailed(handle) from error
        return result.rowcount

    async def rename_handle(
        self, user_id: int, guild_id: int, old: str, new: str
    ) -> bool:
        """Link the member to ``new``, the handle Codeforces now gives their
        account ``old``; whether it was renamed. A member whose handle is no
        longer ``old`` is left as they are.

        A handle that another member of the server has linked, in any case,
        raises ``UniqueConstraintFailed``, and changes nothing.
        """
        async with self.transaction() as db:
            other = await db.fetchone(
                """
                SELECT user_id FROM user_handle
                WHERE guild_id = ? AND UPPER(handle) = UPPER(?) AND user_id != ?
                """,
                (guild_id, new, user_id),
            )
            if other is not None:
                raise UniqueConstraintFailed(new)
            result = await db.execute(
                """
                UPDATE user_handle SET handle = ?
                WHERE user_id = ? AND guild_id = ? AND handle = ?
                """,
                (new, user_id, guild_id, old),
            )
        return result.rowcount == 1

    async def set_inactive(self, guild_id_user_id_pairs: list[tuple[int, int]]) -> int:
        query = """
            UPDATE user_handle SET active = 0
            WHERE guild_id = ? AND user_id = ?
        """
        return await self.database.executemany(query, guild_id_user_id_pairs)

    async def get_handle(self, user_id: int, guild_id: int) -> str | None:
        query = """
            SELECT handle FROM user_handle
            WHERE user_id = ? AND guild_id = ?
        """
        res = await self.database.fetchone(query, (user_id, guild_id))
        return res[0] if res else None

    async def get_user_id(self, handle: str, guild_id: int) -> int | None:
        query = """
            SELECT user_id FROM user_handle
            WHERE UPPER(handle) = UPPER(?) AND guild_id = ?
        """
        res = await self.database.fetchone(query, (handle, guild_id))
        return int(res[0]) if res else None

    async def remove_handle(self, handle: str, guild_id: int) -> int:
        # The rows are found by a SELECT: as a DELETE's own WHERE, SQLite
        # searches the server's handles by guild alone, not by UPPER(handle).
        query = """
            DELETE FROM user_handle WHERE rowid IN (
                SELECT rowid FROM user_handle
                WHERE UPPER(handle) = UPPER(?) AND guild_id = ?
            )
        """
        result = await self.database.execute(query, (handle, guild_id))
        return result.rowcount

    async def get_handles_for_guild(self, guild_id: int) -> list[tuple[int, str]]:
        query = """
            SELECT
                user_id,
                handle
            FROM user_handle
            WHERE guild_id = ? AND active = 1
        """
        res = await self.database.fetchall(query, (guild_id,))
        return [(int(user_id), handle) for user_id, handle in res]

    async def get_handles_anywhere(self, user_id: int) -> list[str]:
        """The member's handles in every server, linked now or before they
        left it.
        """
        query = 'SELECT handle FROM user_handle WHERE user_id = ?'
        return [row.handle for row in await self.database.fetchall(query, (user_id,))]

    async def get_cf_users_for_guild(self, guild_id: int) -> list[Any]:
        """(member id, Codeforces account) of each active member of the server
        with a handle, from the cache.

        The account is found whatever the handle's case, the exact case first.
        A member whose account isn't cached comes with their handle alone, and
        no rating.
        """
        query = """
            SELECT
                u.user_id, u.handle AS stored, c.handle, c.first_name,
                c.last_name, c.country, c.city, c.organization, c.contribution,
                c.rating, c.maxRating, c.last_online_time, c.registration_time,
                c.friend_of_count, c.title_photo
            FROM user_handle AS u
            LEFT JOIN cf_user_cache AS c
            ON UPPER(c.handle) = UPPER(u.handle)
            WHERE u.guild_id = ? AND u.active = 1
        """
        found: dict[int, cf.User] = {}
        for row in await self.database.fetchall(query, (guild_id,)):
            user_id = int(row.user_id)
            if user_id in found and row.handle != row.stored:
                continue  # a row of another case; the exact one wins
            user = cf.User._make(row[2:])
            if user.handle is None:  # not cached
                user = user._replace(handle=row.stored)
            found[user_id] = user
        return list(found.items())

    async def get_reminder_settings(self, guild_id: int) -> Any:
        query = """
            SELECT channel_id, role_id, before
            FROM reminder
            WHERE guild_id = ?
        """
        return await self.database.fetchone(query, (guild_id,))

    async def set_reminder_settings(
        self, guild_id: int, channel_id: int, role_id: int, before: str
    ) -> None:
        query = """
            INSERT INTO reminder (guild_id, channel_id, role_id, before)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET
                channel_id = excluded.channel_id,
                role_id = excluded.role_id,
                before = excluded.before
        """
        await self.database.execute(query, (guild_id, channel_id, role_id, before))

    async def clear_reminder_settings(self, guild_id: int) -> None:
        query = """
            DELETE FROM reminder WHERE guild_id = ?
        """
        await self.database.execute(query, (guild_id,))

    async def get_starboard_entry(
        self, guild_id: int | str, emoji: str
    ) -> tuple[int, int, int] | None:
        async with self.transaction():  # both reads see the same data
            return await self._get_starboard_entry(guild_id, emoji)

    async def _get_starboard_entry(
        self, guild_id: int | str, emoji: str
    ) -> tuple[int, int, int] | None:
        cfg = await self.database.fetchone(
            """
            SELECT channel_id
            FROM starboard_config_v1 WHERE guild_id=? AND emoji=?
            """,
            (guild_id, emoji),
        )
        if not cfg:
            return None
        emo = await self.database.fetchone(
            """
            SELECT threshold, color
            FROM starboard_emoji_v1 WHERE guild_id=? AND emoji=?
            """,
            (guild_id, emoji),
        )
        if not emo:
            # A channel was set for an emoji that was never added, or was
            # deleted: nothing to repost with.
            return None
        return (int(cfg[0]), int(emo[0]), int(emo[1]))

    async def add_starboard_emoji(
        self, guild_id: int | str, emoji: str, threshold: int, color: int
    ) -> int:
        query = """
            INSERT INTO starboard_emoji_v1 (guild_id, emoji, threshold, color)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (guild_id, emoji) DO UPDATE SET
                threshold = excluded.threshold, color = excluded.color
        """
        result = await self.database.execute(query, (guild_id, emoji, threshold, color))
        return result.rowcount

    async def delete_starboard_emoji(self, guild_id: int | str, emoji: str) -> bool:
        """Delete the emoji and its channel, together; whether there was
        either.
        """
        async with self.transaction() as db:
            removed = await db.execute(
                'DELETE FROM starboard_emoji_v1 WHERE guild_id = ? AND emoji = ?',
                (guild_id, emoji),
            )
            cleared = await db.execute(
                'DELETE FROM starboard_config_v1 WHERE guild_id = ? AND emoji = ?',
                (guild_id, emoji),
            )
            return bool(removed.rowcount or cleared.rowcount)

    async def update_starboard_threshold(
        self, guild_id: int | str, emoji: str, threshold: int
    ) -> int:
        result = await self.database.execute(
            """
            UPDATE starboard_emoji_v1
            SET threshold=?
            WHERE guild_id=? AND emoji=?
            """,
            (threshold, guild_id, emoji),
        )
        return result.rowcount

    async def update_starboard_color(
        self, guild_id: int | str, emoji: str, color: int
    ) -> int:
        result = await self.database.execute(
            """
            UPDATE starboard_emoji_v1
            SET color=?
            WHERE guild_id=? AND emoji=?
            """,
            (color, guild_id, emoji),
        )
        return result.rowcount

    async def set_starboard_channel(
        self, guild_id: int | str, emoji: str, channel_id: int | str
    ) -> int:
        query = """
            INSERT INTO starboard_config_v1 (guild_id, emoji, channel_id)
            VALUES (?, ?, ?)
            ON CONFLICT (guild_id, emoji) DO UPDATE SET
                channel_id = excluded.channel_id
        """
        result = await self.database.execute(query, (guild_id, emoji, channel_id))
        return result.rowcount

    async def clear_starboard_channel(self, guild_id: int | str, emoji: str) -> int:
        result = await self.database.execute(
            """
            DELETE FROM starboard_config_v1
            WHERE guild_id = ? AND emoji = ?
            """,
            (guild_id, emoji),
        )
        return result.rowcount

    async def add_starboard_message(
        self,
        original_msg_id: int | str,
        starboard_msg_id: int | str,
        guild_id: int | str,
        emoji: str,
        starboard_channel_id: int | str | None = None,
    ) -> None:
        await self.database.execute(
            """
            INSERT INTO
                starboard_message_v1
                (original_msg_id, starboard_msg_id, guild_id, emoji,
                 starboard_channel_id)
            VALUES (?,?,?,?,?)
            """,
            (original_msg_id, starboard_msg_id, guild_id, emoji, starboard_channel_id),
        )

    async def get_starboard_reposts(
        self, original_msg_id: int
    ) -> list[tuple[str, int, int | None]]:
        """The reposts of a message: (emoji, repost id, its channel's id, or
        None if it wasn't recorded).
        """
        rows = await self.database.fetchall(
            """
            SELECT emoji, starboard_msg_id, starboard_channel_id
            FROM starboard_message_v1
            WHERE original_msg_id = ?
            """,
            (original_msg_id,),
        )
        return [
            (emoji, int(repost), None if channel is None else int(channel))
            for emoji, repost, channel in rows
        ]

    async def get_starboard_emojis(self, guild_id: int) -> list[str]:
        """The server's starboard emojis: those added, and those with a channel."""
        rows = await self.database.fetchall(
            """
            SELECT emoji FROM starboard_emoji_v1 WHERE guild_id = ?
            UNION
            SELECT emoji FROM starboard_config_v1 WHERE guild_id = ?
            ORDER BY emoji
            """,
            (guild_id, guild_id),
        )
        return [emoji for (emoji,) in rows]

    async def get_starboard_original(
        self, starboard_msg_id: int
    ) -> tuple[int, str] | None:
        """The original message and emoji of a repost; None if it isn't one."""
        row = await self.database.fetchone(
            """
            SELECT original_msg_id, emoji FROM starboard_message_v1
            WHERE starboard_msg_id = ?
            """,
            (starboard_msg_id,),
        )
        return None if row is None else (int(row[0]), row[1])

    async def get_starboard_follow_deletes(self, guild_id: int) -> bool:
        """Whether deleting a message in the server deletes its reposts."""
        row = await self.database.fetchone(
            'SELECT follow_deletes FROM starboard_settings_v1 WHERE guild_id = ?',
            (guild_id,),
        )
        return True if row is None else bool(row[0])

    async def set_starboard_follow_deletes(self, guild_id: int, on: bool) -> None:
        await self.database.execute(
            """
            INSERT INTO starboard_settings_v1 (guild_id, follow_deletes)
            VALUES (?, ?)
            ON CONFLICT (guild_id)
            DO UPDATE SET follow_deletes = excluded.follow_deletes
            """,
            (guild_id, int(on)),
        )

    async def check_exists_starboard_message(
        self, original_msg_id: int | str, emoji: str
    ) -> bool:
        row = await self.database.fetchone(
            """
            SELECT 1 AS x
            FROM starboard_message_v1
            WHERE original_msg_id = ? AND emoji = ?
            """,
            (original_msg_id, emoji),
        )
        return bool(row)

    async def remove_starboard_message(
        self,
        *,
        original_msg_id: int | str | None = None,
        emoji: str | None = None,
        starboard_msg_id: int | str | None = None,
    ) -> int:
        if original_msg_id is not None and emoji is not None:
            result = await self.database.execute(
                """
                DELETE FROM starboard_message_v1
                WHERE original_msg_id = ? AND emoji = ?
                """,
                (original_msg_id, emoji),
            )
            rc = result.rowcount
        elif starboard_msg_id is not None:
            result = await self.database.execute(
                """
                DELETE FROM starboard_message_v1
                WHERE starboard_msg_id = ?
                """,
                (starboard_msg_id,),
            )
            rc = result.rowcount
        else:
            rc = 0
        return rc

    async def check_duel_challenge(self, userid: int) -> Any:
        query = """
            SELECT id FROM duel
            WHERE
                (challengee = ? OR challenger = ?)
                AND (status == ? OR status == ?)
        """
        return await self.database.fetchone(
            query, (userid, userid, Duel.ONGOING, Duel.PENDING)
        )

    async def check_duel_accept(self, challengee: int) -> Any:
        query = """
            SELECT
                id, challenger, problem_name, contest_id, p_index, expires_at,
                guild_id
            FROM duel
            WHERE challengee = ? AND status == ?
        """
        return await self.database.fetchone(query, (challengee, Duel.PENDING))

    async def check_duel_decline(self, challengee: int) -> Any:
        query = """
            SELECT id, challenger FROM duel
            WHERE challengee = ? AND status == ?
        """
        return await self.database.fetchone(query, (challengee, Duel.PENDING))

    async def check_duel_withdraw(self, challenger: int) -> Any:
        query = """
            SELECT id, challengee FROM duel
            WHERE challenger = ? AND status == ?
        """
        return await self.database.fetchone(query, (challenger, Duel.PENDING))

    async def check_duel_draw(self, userid: int) -> Any:
        query = """
            SELECT
                id, challenger, challengee, start_time, type, draw_offered_by,
                guild_id
            FROM duel
            WHERE (challenger = ? OR challengee = ?) AND status == ?
        """
        return await self.database.fetchone(query, (userid, userid, Duel.ONGOING))

    async def check_duel_complete(self, userid: int) -> Any:
        query = """
            SELECT
                id, challenger, challengee, start_time, problem_name,
                contest_id, p_index, type, guild_id, challenger_handle,
                challengee_handle
            FROM duel
            WHERE (challenger = ? OR challengee = ?) AND status == ?
        """
        return await self.database.fetchone(query, (userid, userid, Duel.ONGOING))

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
                    if await self.check_duel_challenge(user_id):
                        raise DuelistBusyError(user_id) from error
                raise
            assert result.lastrowid is not None
            return result.lastrowid

    async def get_pending_duels(self) -> list[Any]:
        """Every pending challenge: (id, expires_at)."""
        # status = 0, as the index of pending duels (migration 4) says: SQLite
        # then reads that small index rather than the whole table.
        query = 'SELECT id, expires_at FROM duel WHERE status = 0'
        return await self.database.fetchall(query)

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

    async def get_duel_wins(self, userid: int) -> list[Any]:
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
        return await self.database.fetchall(
            query, (userid, Winner.CHALLENGER, userid, Winner.CHALLENGEE, Duel.COMPLETE)
        )

    async def get_duels(self, userid: int) -> list[Any]:
        query = """
            SELECT
                id, start_time, finish_time, problem_name, challenger,
                challengee, winner, contest_id, p_index
            FROM duel
            WHERE (challengee = ? OR challenger = ?) AND status == ?
            ORDER BY start_time DESC
        """
        return await self.database.fetchall(query, (userid, userid, Duel.COMPLETE))

    async def get_duel_problem_names(self, userid: int) -> list[Any]:
        query = """
            SELECT problem_name
            FROM duel
            WHERE
                (challengee = ? OR challenger = ?)
                AND (status == ? OR status == ?)
        """
        return await self.database.fetchall(
            query, (userid, userid, Duel.COMPLETE, Duel.INVALID)
        )

    async def get_pair_duels(self, userid1: int, userid2: int) -> list[Any]:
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
        return await self.database.fetchall(
            query, (userid1, userid2, userid2, userid1, Duel.COMPLETE)
        )

    async def get_recent_duels(self) -> list[Any]:
        query = """
            SELECT
                id, start_time, finish_time, problem_name, challenger,
                challengee, winner
            FROM duel
            WHERE status == ?
            ORDER BY start_time DESC
            LIMIT 7
        """
        return await self.database.fetchall(query, (Duel.COMPLETE,))

    async def get_ongoing_duels(self) -> list[Any]:
        query = """
            SELECT
                start_time, problem_name, challenger, challengee, contest_id,
                p_index
            FROM duel
            WHERE status == ? ORDER BY start_time DESC
        """
        return await self.database.fetchall(query, (Duel.ONGOING,))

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

    async def is_duelist(self, userid: int) -> Any:
        query = """
            SELECT 1 AS x
            FROM duelist
            WHERE user_id = ?
        """
        return await self.database.fetchone(query, (userid,))

    async def register_duelist(self, userid: int) -> int:
        query = """
            INSERT OR IGNORE INTO duelist (user_id, rating)
            VALUES (?, 1500)
        """
        result = await self.database.execute(query, (userid,))
        return result.rowcount

    async def get_duelists(self) -> list[Any]:
        query = """
            SELECT user_id, rating
            FROM duelist
            ORDER BY rating DESC
        """
        return await self.database.fetchall(query)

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
                ON h.user_id = CAST(d.user_id AS TEXT) AND h.guild_id = ?
            WHERE EXISTS (
                SELECT 1 FROM duel
                WHERE status = ? AND (challenger = d.user_id OR challengee = d.user_id)
            )
            ORDER BY d.rating DESC
        """
        rows = await self.database.fetchall(query, (guild_id, Duel.COMPLETE))
        return [(row.user_id, row.rating, row.handle) for row in rows]

    async def get_complete_official_duels(self) -> list[Any]:
        query = """
            SELECT challenger, challengee, winner, finish_time
            FROM duel
            WHERE
                status=? AND type=?
            ORDER BY finish_time ASC
        """
        return await self.database.fetchall(query, (Duel.COMPLETE, DuelType.OFFICIAL))

    async def get_rankup_channel(self, guild_id: int) -> int | None:
        query = 'SELECT channel_id FROM rankup WHERE guild_id = ?'
        channel_id = await self.database.fetchone(query, (guild_id,))
        return int(channel_id[0]) if channel_id else None

    async def set_rankup_channel(self, guild_id: int, channel_id: int) -> None:
        query = """
            INSERT INTO rankup (guild_id, channel_id) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET channel_id = excluded.channel_id
        """
        await self.database.execute(query, (guild_id, channel_id))

    async def clear_rankup_channel(self, guild_id: int) -> int:
        query = 'DELETE FROM rankup WHERE guild_id = ?'
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def claim_rank_update(self, guild_id: int, contest_id: int) -> bool:
        """Claim the server's rank update after contest ``contest_id``: true
        if this claim is the first, and the caller is to handle it.
        """
        query = """
            INSERT INTO rank_update (guild_id, contest_id, claimed_at)
            VALUES (?, ?, ?)
            ON CONFLICT (contest_id, guild_id) DO NOTHING
        """
        result = await self.database.execute(
            query, (str(guild_id), contest_id, time.time())
        )
        return result.rowcount == 1

    async def rank_update_claims(self, contest_id: int) -> set[int]:
        """The servers whose rank update after contest ``contest_id`` is
        claimed.
        """
        query = 'SELECT guild_id FROM rank_update WHERE contest_id = ?'
        rows = await self.database.fetchall(query, (contest_id,))
        return {int(row.guild_id) for row in rows}

    async def rank_update_start(self) -> float:
        """When rank updates were first recorded: a catch-up handles no
        contest rated before.
        """
        row = await self.database.fetchone(
            'SELECT started_at FROM rank_update_start WHERE id = 1'
        )
        assert row is not None, 'migration 7 records the start'
        return float(row.started_at)

    async def enable_auto_role_update(self, guild_id: int) -> int:
        # The update keeps the row as it is, and counts it, as REPLACE did.
        query = """
            INSERT INTO auto_role_update (guild_id) VALUES (?)
            ON CONFLICT (guild_id) DO UPDATE SET guild_id = excluded.guild_id
        """
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def disable_auto_role_update(self, guild_id: int) -> int:
        query = 'DELETE FROM auto_role_update WHERE guild_id = ?'
        result = await self.database.execute(query, (guild_id,))
        return result.rowcount

    async def has_auto_role_update_enabled(self, guild_id: int) -> bool:
        query = 'SELECT 1 AS x FROM auto_role_update WHERE guild_id = ?'
        return await self.database.fetchone(query, (guild_id,)) is not None

    async def update_status(self, guild_id: int, active_ids: list[int]) -> int:
        placeholders = ', '.join(['?'] * len(active_ids))
        if not active_ids:
            return 0
        active_query = """
            UPDATE user_handle
            SET active = 1
            WHERE user_id IN ({})
            AND guild_id = ?
        """.format(placeholders)
        result = await self.database.execute(active_query, (*active_ids, guild_id))
        return result.rowcount

    async def mark_active_members(
        self, guild_id: int, member_ids: Collection[int], *, force: bool = False
    ) -> StatusChange:
        """Mark the handles of the server's members ``member_ids`` active and
        all others inactive, in one transaction.

        Unless ``force``, a change that would mark too many handles inactive at
        once (see ``too_many_inactive``) raises ``TooManyInactiveError``, and
        changes nothing.
        """
        present = {str(member_id) for member_id in member_ids}
        async with self.transaction() as db:
            rows = await db.fetchall(
                'SELECT user_id, active FROM user_handle WHERE guild_id = ?',
                (guild_id,),
            )
            active = [str(row.user_id) for row in rows if row.active == 1]
            inactive = [str(row.user_id) for row in rows if row.active != 1]
            to_activate = [user_id for user_id in inactive if user_id in present]
            to_deactivate = [user_id for user_id in active if user_id not in present]
            if not force and too_many_inactive(len(to_deactivate), len(active)):
                raise TooManyInactiveError(len(to_deactivate), len(active))
            if to_activate:
                await db.executemany(
                    'UPDATE user_handle SET active = 1'
                    ' WHERE user_id = ? AND guild_id = ?',
                    [(user_id, guild_id) for user_id in to_activate],
                )
            if to_deactivate:
                await db.executemany(
                    'UPDATE user_handle SET active = 0'
                    ' WHERE user_id = ? AND guild_id = ?',
                    [(user_id, guild_id) for user_id in to_deactivate],
                )
        return StatusChange(
            activated=len(to_activate),
            deactivated=len(to_deactivate),
            active=len(active) - len(to_deactivate) + len(to_activate),
        )

    # Rated VC stuff

    async def create_rated_vc(
        self,
        contest_id: int,
        start_time: float,
        finish_time: float,
        guild_id: int | str,
        user_ids: Collection[int | str],
    ) -> int:
        """Store an ongoing rated vc of the members ``user_ids``; its id.

        Members already in an ongoing one raise ``RatedVcBusyError``, and
        nothing is stored. ``user_ids`` must name each member once.

        They are looked for before anything is written, so that a refusal
        leaves nothing behind even inside a caller's transaction: the
        database's own refusal (see migration 3) would undo only the member
        it refused.
        """
        ids = [str(user_id) for user_id in user_ids]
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

    async def get_rated_vc(self, vc_id: int) -> Any:
        query = 'SELECT * FROM rated_vcs WHERE id = ? '
        return await self.database.fetchone(query, (vc_id,))

    async def get_ongoing_rated_vc_ids(self) -> list[int]:
        query = 'SELECT id FROM rated_vcs WHERE status = ? '
        vcs = await self.database.fetchall(query, (RatedVC.ONGOING,))
        return [vc.id for vc in vcs]

    async def get_rated_vc_members(self, vc_id: int) -> list[Any]:
        """Each member of rated vc ``vc_id``: their id, and when they left it
        after its first standings, or None.
        """
        query = 'SELECT user_id, left_at FROM rated_vc_users WHERE vc_id = ? '
        return await self.database.fetchall(query, (vc_id,))

    async def get_rated_vc_user_ids(self, vc_id: int) -> list[str]:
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
            query, (ResultsPost.STARTED, str(channel_id), parts, vc_id)
        )

    async def set_rated_vc_results_post(self, vc_id: int, state: ResultsPost) -> None:
        query = 'UPDATE rated_vcs SET results_post = ? WHERE id = ?'
        await self.database.execute(query, (state, vc_id))

    async def set_rated_vc_standings_message(self, vc_id: int, message_id: int) -> None:
        query = 'UPDATE rated_vcs SET standings_message_id = ? WHERE id = ?'
        await self.database.execute(query, (str(message_id), vc_id))

    async def get_rated_vc_results(self, vc_id: int) -> list[Any]:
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
        return await self.database.fetchall(query, (vc_id,))

    async def update_vc_rating(self, vc_id: int, user_id: str, rating: int) -> None:
        query = """
            INSERT INTO rated_vc_users (vc_id, user_id, rating)
            VALUES (?, ?, ?)
            ON CONFLICT (vc_id, user_id) DO UPDATE SET rating = excluded.rating
        """
        await self.database.execute(query, (vc_id, user_id, rating))

    async def record_rated_vc_results(
        self,
        vc_id: int,
        deltas: Mapping[str, int | None],
        *,
        post: bool = True,
        finished_at: float | None = None,
    ) -> dict[str, tuple[int, int]]:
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
        changes: dict[str, tuple[int, int]] = {}
        removed: list[tuple[int, str]] = []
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
            (int(row.user_id), row.handle, row.rating)
            for row in rows
            if row.rating is not None
        ]

    @overload
    async def get_vc_rating(
        self, user_id: int | str | None, default_if_not_exist: Literal[True] = True
    ) -> int: ...

    @overload
    async def get_vc_rating(
        self, user_id: int | str | None, default_if_not_exist: bool
    ) -> int | None: ...

    async def get_vc_rating(
        self, user_id: int | str | None, default_if_not_exist: bool = True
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

    async def get_vc_rating_history(self, user_id: int | str) -> list[Any]:
        """Return [vc_id, rating]."""
        query = """
            SELECT
                vc_id,
                rating
            FROM rated_vc_users
            WHERE user_id = ? AND rating IS NOT NULL
        """
        return await self.database.fetchall(query, (user_id,))

    async def set_rated_vc_channel(self, guild_id: int, channel_id: int) -> None:
        query = """
            INSERT INTO rated_vc_settings (guild_id, channel_id) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET channel_id = excluded.channel_id
        """
        await self.database.execute(query, (guild_id, channel_id))

    async def get_rated_vc_channel(self, guild_id: int) -> int | None:
        query = 'SELECT channel_id FROM rated_vc_settings WHERE guild_id = ?'
        channel_id = await self.database.fetchone(query, (guild_id,))
        return int(channel_id[0]) if channel_id else None

    async def leave_ongoing_rated_vc(self, user_id: str, guild_id: int | str) -> int:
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
            query, (user_id, RatedVC.ONGOING, str(guild_id))
        )
        return result.rowcount

    async def get_ongoing_rated_vc_of(self, user_id: str) -> Any:
        """The ongoing rated vc the member is in, in any server, or None. A
        member is in one at most (see migration 3).
        """
        query = """
            SELECT v.* FROM rated_vc_users AS u JOIN rated_vcs AS v ON v.id = u.vc_id
            WHERE u.user_id = ? AND v.status = ?
        """
        return await self.database.fetchone(query, (user_id, RatedVC.ONGOING))

    async def leave_rated_vc(
        self, vc_id: int, user_id: str, *, now: float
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

    # Trust referrals

    async def claim_referral(
        self,
        guild_id: int,
        referrer_id: int,
        target_id: int,
        *,
        now: float,
        cap: int | None,
    ) -> ReferralClaim:
        """Record that ``referrer_id`` makes ``target_id`` trusted in server
        ``guild_id`` at ``now``, unless they already made ``cap`` members
        trusted there in the 24 hours before; ``cap`` None is no limit.

        Counting and recording happen in one transaction, which every other
        task waits for, so that two referrals at once can't both take the
        last place.
        """
        since = now - REFERRAL_WINDOW
        count_query = """
            SELECT COUNT(*) AS n, MIN(referred_at) AS oldest FROM (
                SELECT referred_at FROM trust_referral
                WHERE guild_id = ? AND referrer_id = ? AND referred_at > ?
                ORDER BY referred_at DESC LIMIT ?
            )
        """
        insert_query = """
            INSERT INTO trust_referral (guild_id, referrer_id, target_id, referred_at)
            VALUES (?, ?, ?, ?)
        """
        async with self.transaction() as db:
            if cap is not None:
                row = await db.fetchone(
                    count_query, (str(guild_id), str(referrer_id), since, cap)
                )
                assert row is not None, 'COUNT always gives a row'
                if row.n >= cap:
                    # A place comes free when the oldest of the last ``cap``
                    # turns 24 hours old.
                    return ReferralClaim(None, float(row.oldest) + REFERRAL_WINDOW)
            result = await db.execute(
                insert_query, (str(guild_id), str(referrer_id), str(target_id), now)
            )
            assert result.lastrowid is not None
            return ReferralClaim(result.lastrowid, None)

    async def drop_referral(self, referral_id: int) -> None:
        """Forget a referral that didn't make its member trusted after all, so
        that it doesn't count toward the limit.
        """
        await self.database.execute(
            'DELETE FROM trust_referral WHERE id = ?', (referral_id,)
        )

    async def referrals_by(self, guild_id: int, member_id: int) -> list[Referral]:
        """The members ``member_id`` made trusted in server ``guild_id``,
        newest first.
        """
        query = """
            SELECT referrer_id, target_id, referred_at FROM trust_referral
            WHERE guild_id = ? AND referrer_id = ?
            ORDER BY referred_at DESC
        """
        rows = await self.database.fetchall(query, (str(guild_id), str(member_id)))
        return [_referral(row) for row in rows]

    async def referrals_of(self, guild_id: int, member_id: int) -> list[Referral]:
        """Who made ``member_id`` trusted in server ``guild_id``, newest
        first: more than one if they lost the role and were referred again.
        """
        query = """
            SELECT referrer_id, target_id, referred_at FROM trust_referral
            WHERE guild_id = ? AND target_id = ?
            ORDER BY referred_at DESC
        """
        rows = await self.database.fetchall(query, (str(guild_id), str(member_id)))
        return [_referral(row) for row in rows]

    # The roles the bot gives

    async def get_bot_roles(self, guild_id: int) -> dict[str, int]:
        """The roles the server ``guild_id`` chose, by ID, by purpose."""
        query = 'SELECT role_key, role_id FROM bot_role WHERE guild_id = ?'
        rows = await self.database.fetchall(query, (str(guild_id),))
        return {row.role_key: int(row.role_id) for row in rows}

    async def set_bot_role(self, guild_id: int, key: str, role_id: int) -> None:
        query = """
            INSERT INTO bot_role (guild_id, role_key, role_id) VALUES (?, ?, ?)
            ON CONFLICT (guild_id, role_key) DO UPDATE SET role_id = excluded.role_id
        """
        await self.database.execute(query, (str(guild_id), key, str(role_id)))

    async def adopt_bot_role(self, guild_id: int, key: str, role_id: int) -> int:
        """Choose ``role_id`` for ``key`` unless a role is chosen already; the
        role chosen, so that two first uses at once agree.
        """
        async with self.transaction() as db:
            await db.execute(
                'INSERT INTO bot_role (guild_id, role_key, role_id) VALUES (?, ?, ?)'
                ' ON CONFLICT (guild_id, role_key) DO NOTHING',
                (str(guild_id), key, str(role_id)),
            )
            row = await db.fetchone(
                'SELECT role_id FROM bot_role WHERE guild_id = ? AND role_key = ?',
                (str(guild_id), key),
            )
        return int(row.role_id)

    async def clear_bot_role(self, guild_id: int, key: str) -> int:
        query = 'DELETE FROM bot_role WHERE guild_id = ? AND role_key = ?'
        result = await self.database.execute(query, (str(guild_id), key))
        return result.rowcount

    # Access settings

    async def get_all_access_settings(self) -> list[tuple[int, str]]:
        """Returns every server's (guild id, settings) row, sorted by guild id.

        A row that set_access_settings could not have written raises ValueError
        instead of being skipped, since skipping it could drop a server's limits.
        """
        query = 'SELECT guild_id, settings FROM access_settings'
        rows: list[tuple[int, str]] = []
        for guild_id, settings in await self.database.fetchall(query):
            parsed = _guild_id_from_text(guild_id)
            if parsed is None or not isinstance(settings, str):
                raise ValueError(
                    f'Unreadable access_settings row for guild {guild_id!r}'
                )
            rows.append((parsed, settings))
        return sorted(rows)

    async def set_access_settings(self, guild_id: int, settings: str) -> None:
        """Stores a server's access settings, replacing any it had."""
        # Other types could store a row that makes every later read fail.
        if type(guild_id) is not int:
            raise TypeError(f'guild_id must be an int, not {type(guild_id).__name__}')
        if not isinstance(settings, str):
            raise TypeError(f'settings must be a str, not {type(settings).__name__}')
        query = """
            INSERT INTO access_settings (guild_id, settings) VALUES (?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET settings = excluded.settings
        """
        await self.database.execute(query, (str(guild_id), settings))

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()


class DummyUserDbConn(UserDbConn):
    """The user database under --nodb: any use raises
    ``DatabaseDisabledError``. A ``UserDbConn`` to the type checker, as the
    bot's user_db is one.
    """

    def __init__(self) -> None:
        pass  # nothing to open

    def __getattribute__(self, item: str) -> Any:
        raise DatabaseDisabledError
