"""Members' Codeforces handles in each server, whether each is active, and
the Codeforces accounts cached for them.
"""

import dataclasses
import sqlite3
from collections.abc import Collection, Iterable
from typing import Any, NamedTuple

from tle.util import codeforces_api as cf
from tle.util.db.user._base import Repository, UserDbError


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


class MemberAccount(NamedTuple):
    """A server member's linked handle, and what the cache holds of its account.

    A member whose account isn't cached has their handle alone: no country and
    no rating.
    """

    user_id: int
    handle: str
    country: str | None
    rating: int | None
    maxRating: int | None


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


class HandleRepo(Repository):
    async def cache_cf_user(self, user: cf.User) -> int:
        result = await self.database.execute(_CF_USER_UPSERT, user)
        return result.rowcount

    async def cache_cf_users(self, users: Iterable[cf.User]) -> int:
        """Cache each of ``users``, in one statement; the rows changed."""
        return await self.database.executemany(_CF_USER_UPSERT, users)

    async def fetch_cf_user(self, handle: str) -> cf.User | None:
        query = """
            SELECT
                handle, first_name, last_name, country, city, organization,
                contribution, rating, maxRating, last_online_time,
                registration_time, friend_of_count, title_photo
            FROM cf_user_cache
            WHERE UPPER(handle) = UPPER(?)
        """
        row = await self.database.fetchone(query, (handle,))
        return None if row is None else cf.fix_urls(_cached_user(row))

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
        return res[0] if res else None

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
        return [(user_id, handle) for user_id, handle in res]

    async def get_handles_anywhere(self, user_id: int) -> list[str]:
        """The member's handles in every server, linked now or before they
        left it.
        """
        query = 'SELECT handle FROM user_handle WHERE user_id = ?'
        return [row.handle for row in await self.database.fetchall(query, (user_id,))]

    async def get_cf_users_for_guild(self, guild_id: int) -> list[MemberAccount]:
        """Each active member of the server with a handle, and their account
        from the cache.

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
        found: dict[int, MemberAccount] = {}
        for row in await self.database.fetchall(query, (guild_id,)):
            user_id = row.user_id
            if user_id in found and row.handle != row.stored:
                continue  # a row of another case; the exact one wins
            found[user_id] = MemberAccount(
                user_id=user_id,
                handle=row.stored if row.handle is None else row.handle,
                country=row.country,
                rating=row.rating,
                maxRating=row.maxRating,
            )
        return list(found.values())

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
        present = set(member_ids)
        async with self.transaction() as db:
            rows = await db.fetchall(
                'SELECT user_id, active FROM user_handle WHERE guild_id = ?',
                (guild_id,),
            )
            active = [row.user_id for row in rows if row.active == 1]
            inactive = [row.user_id for row in rows if row.active != 1]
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


def _cached_user(row: Any) -> cf.User:
    """A Codeforces account from the columns of cf_user_cache, by name."""
    return cf.User(
        handle=row.handle,
        firstName=row.first_name,
        lastName=row.last_name,
        country=row.country,
        city=row.city,
        organization=row.organization,
        contribution=row.contribution,
        rating=row.rating,
        maxRating=row.maxRating,
        lastOnlineTimeSeconds=row.last_online_time,
        registrationTimeSeconds=row.registration_time,
        friendOfCount=row.friend_of_count,
        titlePhoto=row.title_photo,
    )
