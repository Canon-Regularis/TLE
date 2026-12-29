"""Linking members to Codeforces handles: TLE's handle table and rank roles.

TLE's ``;handle set`` and ``;handle identify`` (through ``tle.util.oauth``) and
KCPC's ``/link codeforces`` (through ``tle.kcpc.bot.codeforces_links``) all link
handles here, so a linked member gets the same table entry and roles whichever
way they linked.

The functions take a ``log`` to warn on, so that TLE's ``Handles`` cog keeps
logging through its own logger.
"""

import dataclasses
import datetime as dt
import logging

import discord
from discord.ext import commands

from tle import constants
from tle.util import bot_roles, codeforces_api as cf, db, discord_common, markdown

logger = logging.getLogger(__name__)


class HandleLinkError(commands.CommandError):
    """A handle could not be linked, for a reason to show the user.

    It is raised before anything is written, so the member is left as they were.
    """


class HandleTakenError(HandleLinkError):
    """Another member of the guild has the handle already."""


class AlreadyLinkedError(HandleLinkError):
    """The member has a handle already, which ``link_handle`` was told not to
    replace.
    """


@dataclasses.dataclass(frozen=True)
class LinkResult:
    """A link that was saved: ``role_problem`` says why the member didn't get
    their rank role, if they didn't.
    """

    role_problem: str | None = None


# The ranks from Candidate Master up take a member out of purgatory, and may
# make them trusted.
_HIGH_RATING = 1900


def _is_high(rank: cf.Rank) -> bool:
    return rank.low is not None and rank.low >= _HIGH_RATING


def rank_role_in(
    guild: discord.Guild,
    roles: dict[str, discord.Role | bot_roles.RoleChoiceError],
    rank: cf.Rank,
) -> discord.Role | None:
    """The role ``guild`` gives for ``rank``, from ``roles`` as
    ``bot_roles.rank_roles`` gives them; None if unrated.

    Raises ``HandleLinkError``, naming the fix, if the server has no role for
    the rank, several share its name, or the bot must not give it.
    """
    if rank == cf.UNRATED_RANK:
        return None
    role = roles[rank.title]
    if isinstance(role, bot_roles.RoleChoiceError):
        raise HandleLinkError(str(role)) from role
    problem = discord_common.chosen_role_problem(role, guild.me)
    if problem is not None:
        raise HandleLinkError(
            f"I can't give the role for rank {markdown.code(rank.title)}: "
            f'{problem.text}. Ask an admin to fix it, or to choose another with '
            f'`/access role {bot_roles.RANK_SPECS[rank.title].which}`.'
        )
    return role


async def rank_roles(
    guild: discord.Guild, user_db: db.UserDbConn
) -> dict[str, discord.Role | bot_roles.RoleChoiceError]:
    """The role ``guild`` gives for each rank; see ``bot_roles.rank_roles``."""
    return await bot_roles.rank_roles(guild, user_db, adopt=True)


async def rank_role(
    guild: discord.Guild, rank: cf.Rank, user_db: db.UserDbConn
) -> discord.Role | None:
    """The role ``guild`` gives for ``rank``; see ``rank_role_in``."""
    return rank_role_in(guild, await rank_roles(guild, user_db), rank)


async def link_handle(
    user_db: db.UserDbConn,
    guild: discord.Guild,
    member: discord.Member,
    user: cf.User,
    *,
    reason: str = 'New handle set for user',
    log: logging.Logger = logger,
    replace: bool = True,
) -> LinkResult:
    """Link ``member`` to the Codeforces account ``user`` in ``guild``.

    The member's handle becomes ``user.handle``, replacing any other, the
    account is cached, and the member gets the role for its rank in place of
    any other rank role (see ``update_member_rank_role``). The audit log shows
    ``reason`` for the role changes.

    The role is found and checked before anything is written, so a guild
    without one the bot may give leaves the member unlinked rather than linked
    without a role. Raises ``HandleLinkError`` for that, and
    ``HandleTakenError`` if another member of the guild has the handle. With
    ``replace`` False, a member who has a handle keeps it: ``AlreadyLinkedError``,
    checked in the transaction that would write the link, so that a handle set
    meanwhile, by a moderator say, is never overwritten. Once the link is
    saved, nothing raises: if Discord refuses the roles, the result says why.
    """
    roles = await bot_roles.rank_roles(guild, user_db, adopt=True)
    rank_role_in(guild, roles, user.rank)
    try:
        # The link and the account it shows, together.
        async with user_db.transaction():
            if not replace and await user_db.handles.get_handle(member.id, guild.id):
                raise AlreadyLinkedError('You have already linked a Codeforces handle.')
            await user_db.handles.set_handle(member.id, guild.id, user.handle)
            await user_db.handles.cache_cf_user(user)
    except db.UniqueConstraintFailed as exc:
        raise HandleTakenError(
            f'The handle {markdown.code(user.handle)} is already associated with '
            'another user.'
        ) from exc
    problem = await rank_role_problem(
        member, user.rank, reason=reason, user_db=user_db, log=log, roles=roles
    )
    if problem is not None:
        log.info(
            f'Member {member.id} linked to {user.handle} in server {guild.id}, '
            f'without their rank role: {problem}'
        )
    return LinkResult(problem)


async def rank_role_problem(
    member: discord.Member,
    rank: cf.Rank,
    *,
    reason: str,
    user_db: db.UserDbConn,
    log: logging.Logger = logger,
    roles: dict[str, discord.Role | bot_roles.RoleChoiceError] | None = None,
) -> str | None:
    """Give ``member`` the role for ``rank``, as ``update_member_rank_role``
    does; why it couldn't, or None. For a member whose handle is saved
    already, where a role problem is worth saying, not failing over.
    """
    try:
        await update_member_rank_role(
            member, rank, reason=reason, user_db=user_db, log=log, roles=roles
        )
    except discord_common.RoleRefused as error:
        return error.problem.text
    except discord.Forbidden:  # taking the other rank roles away
        return discord_common.REFUSED_BY_DISCORD
    except discord.HTTPException as error:
        return f'Discord failed ({error.status} {error.text})'
    except HandleLinkError as error:  # no role it may give, or deleted meanwhile
        return str(error)
    return None


async def update_member_rank_role(
    member: discord.Member,
    rank: cf.Rank,
    *,
    reason: str,
    user_db: db.UserDbConn,
    log: logging.Logger = logger,
    roles: dict[str, discord.Role | bot_roles.RoleChoiceError] | None = None,
) -> None:
    """Give ``member`` the role for ``rank``, none if unrated, in place of
    any other rank role.

    The other rank roles are those chosen for the other ranks, and roles
    named after a rank, but only those the bot may give: never one of TLE's,
    one managed by Discord, one above the bot, or one with a moderation
    permission. A rank of Candidate Master or
    above also takes the member out of purgatory, and may make them trusted
    (see ``maybe_add_trusted_role``). ``roles`` saves choosing them again.

    Raises ``HandleLinkError`` if the server has no role for the rank the bot
    may give, ``discord_common.RoleRefused`` or ``discord.HTTPException`` if
    Discord refuses or fails.
    """
    guild = member.guild
    if roles is None:
        roles = await bot_roles.rank_roles(guild, user_db, adopt=True)
    role_to_assign = rank_role_in(guild, roles, rank)
    if _is_high(rank):
        await maybe_add_trusted_role(member, user_db=user_db, log=log)
    chosen = {role.id for role in roles.values() if isinstance(role, discord.Role)}
    titles = set(bot_roles.RANK_SPECS)
    to_remove = [
        role
        for role in member.roles
        if role != role_to_assign
        and (role.id in chosen or role.name in titles)
        and discord_common.chosen_role_problem(role, guild.me) is None
    ]
    if _is_high(rank) and discord_common.has_role(member, constants.TLE_PURGATORY):
        purgatory = discord_common.only_role(guild, constants.TLE_PURGATORY)
        if purgatory is not None and purgatory in member.roles:
            to_remove.append(purgatory)
    if to_remove:
        await member.remove_roles(*to_remove, reason=reason)
    if role_to_assign is not None and role_to_assign not in member.roles:
        await discord_common.give_role(member, role_to_assign, reason=reason)


async def maybe_add_trusted_role(
    member: discord.Member,
    *,
    user_db: db.UserDbConn,
    log: logging.Logger = logger,
) -> None:
    """Add trusted role for eligible users.

    Condition: `member` has been 1900+ for any amount of time before o1 release.
    The trusted role is the one the server chose, or else the one
    ``constants.TLE_TRUSTED`` names (``discord_common.staff_role``).
    """
    handle = await user_db.handles.get_handle(member.id, member.guild.id)
    if not handle:
        log.warning(
            f'WARN: handle not found in guild {member.guild.name} ({member.guild.id})'
        )
        return
    trusted_role = discord_common.staff_role(member.guild, 'trusted')
    if not trusted_role:
        shared = discord_common.staff_role_shared(member.guild, 'trusted')
        log.warning(
            "WARN: 'Trusted' role not found in guild"
            f' {member.guild.name} ({member.guild.id})'
            + (': several roles share its name' if shared else '')
        )
        return

    if trusted_role not in member.roles:
        # o1 released sept 12 2024
        cutoff_timestamp = dt.datetime(2024, 9, 11, tzinfo=dt.timezone.utc).timestamp()
        try:
            # It waits its turn, even in a command: a refusal would skip the
            # trusted role, and nothing asks again before the next rank update.
            with cf.waiting_its_turn():
                rating_changes = await cf.user.rating(handle=handle)
        except cf.HandleNotFoundError:
            # User rating info not found via API, ignore for trusted check
            log.info(
                f'INFO: Rating history not found for handle {handle}'
                ' during trusted check.'
            )
            return
        except cf.CodeforcesApiError as e:
            # Such as Codeforces being down: no bug. As a warning, it would
            # post a line for each member checked. The client warns about what
            # matters: an outage that lasts, or a refusal it doesn't expect.
            log.info(
                f'INFO: Rating history of {handle} not fetched during trusted'
                f' check: {e!r}'
            )
            return

        if any(
            change.newRating >= 1900
            and change.ratingUpdateTimeSeconds < cutoff_timestamp
            for change in rating_changes
        ):
            try:
                await discord_common.give_role(
                    member,
                    trusted_role,
                    reason='Historical rating >= 1900 before Aug 2024',
                )
            except discord_common.RoleRefused as e:
                log.warning(
                    f"WARN: Can't add Trusted role to {member.display_name} in"
                    f' {member.guild.name}: {e.problem.text}'
                )
            except discord.HTTPException as e:
                log.warning(
                    f'WARN: Failed to add Trusted role to'
                    f' {member.display_name} in {member.guild.name}: {e}'
                )
