"""Members' Codeforces handles, which KCPC shares with TLE.

TLE keeps each member's Codeforces handle in its user database, and its own
features (gitgud, duels, rank roles) read them from there. KCPC reads and links
handles only through this module: it is the one KCPC module that may use TLE's
``tle.util.handle_linking``, ``tle.util.codeforces_api`` and
``tle.util.bot_roles``. A handle linked here is linked for TLE too, rank role
included, as with ``;handle set``.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import discord
from discord.ext import commands

from tle.kcpc.core.errors import ExternalServiceError, KcpcDisabledError, KcpcUserError
from tle.util import bot_roles, codeforces_api as cf, handle_linking, markdown

logger = logging.getLogger(__name__)

# Shown in the server's audit log for the rank role changes.
_LINK_REASON = 'Codeforces handle verified with /link'
_NOT_RESPONDING = 'Codeforces is not responding right now. Please try again later.'


def _failure_text(exc: BaseException) -> str:
    """What to tell the member when asking Codeforces failed. A call refused
    because too many wait ahead of it says so: see cf.CodeforcesBusyError.
    """
    if isinstance(exc, cf.CodeforcesBusyError):
        return str(exc)
    return _NOT_RESPONDING


class RankRoleRefused(KcpcUserError):
    """The handle was linked, but the member didn't get their rank role."""


async def linked_handle(bot: commands.Bot, guild_id: int, user_id: int) -> str | None:
    """The member's Codeforces handle, as TLE has it, or None."""
    handle: str | None = await _user_db(bot).get_handle(user_id, guild_id)
    return handle


async def guild_handles(bot: commands.Bot, guild_id: int) -> list[tuple[int, str]]:
    """``(user_id, handle)`` for each active member of the guild with a handle.

    TLE marks the members who left the guild inactive.
    """
    handles: list[tuple[int, str]] = await _user_db(bot).get_handles_for_guild(guild_id)
    return handles


async def handle_holder(bot: commands.Bot, guild_id: int, handle: str) -> int | None:
    """The id of whoever has ``handle`` in the guild in TLE's table, or None.

    It ignores case, as Codeforces does, and counts members who left the guild:
    TLE keeps their handles, marked inactive, and won't link those to anyone else.
    """
    user_id: int | None = await _user_db(bot).get_user_id(handle.strip(), guild_id)
    return user_id


async def rank_role_problem(bot: commands.Bot, role: discord.Role) -> str | None:
    """Why members must not give themselves ``role``, or None: it is a
    Codeforces rank's role, which TLE's rank update gives or takes away
    (``bot_roles.purpose_problem``), such as 'the bot gives it for rank
    Expert'. Members may see the reason.

    Without TLE's database, nothing chosen is known: a rank's roles are those
    named after it.
    """
    user_db = getattr(bot, 'user_db', None)
    return await bot_roles.purpose_problem(role, user_db)


async def rank_role_check(
    bot: commands.Bot, guild: discord.Guild
) -> Callable[[int | None], None]:
    """A check that the guild has a role it may give for a Codeforces rating's
    rank: the check ``link`` makes before linking anything, for a caller that
    learns the rating later.

    The check raises ``KcpcUserError``, naming the fix, if the server has no
    such role, several share its name, or the bot must not give it. An unrated
    account (``None``) needs no role.
    """
    roles = await handle_linking.rank_roles(guild, _user_db(bot))

    def check(rating: int | None) -> None:
        try:
            handle_linking.rank_role_in(guild, roles, cf.rating2rank(rating))
        except handle_linking.HandleLinkError as exc:
            raise KcpcUserError(str(exc)) from exc

    return check


async def link(
    bot: commands.Bot, guild: discord.Guild, member: discord.Member, handle: str
) -> None:
    """Link ``member`` to the Codeforces account ``handle``, for TLE and KCPC alike.

    It does what TLE's ``;handle set`` does: the account's handle, in its
    canonical case, replaces any the member had, and the member gets the role
    for its rank. A caller that must not replace a handle checks
    ``linked_handle`` first.

    Raises ``KcpcUserError`` if Codeforces has no such user, if another member
    has the handle, or if the server has no role for the account's rank that
    the bot may give; then nothing is changed. Raises ``ExternalServiceError``
    if Codeforces fails. Raises ``RankRoleRefused``, naming the problem, if the
    member didn't get their rank role, which comes after the handle is linked:
    the handle stays linked. ``handle_linking`` has logged it.
    """
    user_db = _user_db(bot)
    user = await _fetch_user(handle)
    try:
        result = await handle_linking.link_handle(
            user_db, guild, member, user, reason=_LINK_REASON
        )
    except handle_linking.HandleLinkError as exc:
        raise KcpcUserError(str(exc)) from exc
    # The member's sign-ins with TLE's /handle identify can no longer link
    # anything. Duck-typed: KCPC may not import tle.util.oauth.
    sign_ins = getattr(bot, 'oauth_state_store', None)
    if sign_ins is not None:
        sign_ins.revoke(member.id)
    if result.role_problem is not None:
        raise RankRoleRefused(
            'Your Codeforces account '
            f"{markdown.escape(user.handle)} is linked, but I couldn't give you "
            f'your rank role: {result.role_problem}. Ask an admin to fix the role.'
        )


async def _fetch_user(handle: str) -> cf.User:
    try:
        (user,) = await cf.user.info(handles=[handle])
    except cf.HandleNotFoundError:
        raise KcpcUserError(
            f'No Codeforces user called {markdown.escape(handle)}.'
        ) from None
    # TLE's client lets its session's timeout through uncaught.
    except (cf.CodeforcesApiError, asyncio.TimeoutError) as exc:
        raise ExternalServiceError('Codeforces', _failure_text(exc)) from exc
    return user


def _user_db(bot: commands.Bot) -> Any:
    """TLE's user database, which TLE attaches to the bot before KCPC starts.

    It is typed loosely because its class lives in ``tle.util.db``, which KCPC
    may not import.
    """
    user_db = getattr(bot, 'user_db', None)
    if user_db is None:
        raise KcpcDisabledError()
    return user_db
