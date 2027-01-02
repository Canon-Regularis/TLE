import asyncio
import dataclasses
import functools
import logging
import math
import random
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal, cast

import discord
from discord.ext import commands
from discord.ui.select import BaseSelect

from tle import constants
from tle.util import codeforces_api as cf, db, markdown

logger = logging.getLogger(__name__)

_CF_COLORS = (0xFFCA1F, 0x198BCC, 0xFF2020)
_SUCCESS_GREEN = 0x28A745
_ALERT_AMBER = 0xFFBF00

# Replies to command errors. They never name a role or an id.
NOT_ALLOWED_MESSAGE = "You can't use this command."
ALREADY_RUNNING_MESSAGE = 'That command is already running. Try again when it finishes.'
UNEXPECTED_ERROR_MESSAGE = 'Something went wrong. The error has been logged.'
# For a command used in private messages, slash or not.
PRIVATE_MESSAGES_MESSAGE = 'Commands work only in servers, not in private messages.'
# For a command that makes the channel it is used in the one the bot posts in,
# used in a thread: discord.py forgets a thread once it closes after a while
# without messages, so the bot would no longer find it.
NOT_IN_A_THREAD_MESSAGE = (
    'Use this command in a channel, not a thread: a thread closes after a '
    "while, and the bot then can't find it."
)

# How long the refusal of a prefix command stays in the channel, unless the
# refusal says otherwise, and how often one member gets one in a server.
REFUSAL_DELETE_AFTER = 20.0
REFUSAL_THROTTLE_SECONDS = 30.0


class AccessDenied(commands.CheckFailure):
    """The access rules refuse a command; ``text`` is the reply to the member.

    With ``silent`` there is no reply at all, as if the command did not exist;
    without it, a missing ``text`` gets ``NOT_ALLOWED_MESSAGE``.
    ``bot_error_handler`` sends the reply privately on slash. For a prefix
    command the channel sees it, so it is deleted after ``delete_after``
    seconds (by default ``REFUSAL_DELETE_AFTER``), and a member gets at most
    one in a server every ``REFUSAL_THROTTLE_SECONDS``.
    """

    def __init__(
        self,
        text: str | None,
        *,
        silent: bool = False,
        delete_after: float | None = None,
    ) -> None:
        super().__init__(text)
        self.text = text
        self.silent = silent
        self.delete_after = delete_after


class PrivateAnswerExpired(commands.CommandError):
    """A private answer came after the interaction expired.

    It is dropped, never posted publicly: discord.py would otherwise post it
    in the channel, for everyone to see.
    """

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message or 'The interaction expired before its private answer was sent.'
        )


class RefusalThrottle:
    """Lets one refusal per key through in each ``window`` seconds.

    Keys are (guild id, member id). Keys whose window has passed are
    forgotten, so it holds only the refusals of the last ``window`` seconds.
    """

    def __init__(
        self, window: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.window = window
        self._clock = clock
        self._sent: dict[tuple[int | None, int], float] = {}

    def allow(self, key: tuple[int | None, int]) -> bool:
        """Whether a refusal for ``key`` may be sent now; if so, it counts."""
        now = self._clock()
        self._sent = {
            seen: at for seen, at in self._sent.items() if now - at < self.window
        }
        if key in self._sent:
            return False
        self._sent[key] = now
        return True

    def clear(self) -> None:
        self._sent.clear()

    def __len__(self) -> int:
        return len(self._sent)


# For the refusals of prefix commands, which the channel sees. Slash refusals
# are private, and each gets its reply.
refusal_throttle = RefusalThrottle(REFUSAL_THROTTLE_SECONDS)

# Discord's limits: on a message's text, on an embed's description and on a
# field's value, on an embed's fields, on the characters of a message's embeds
# in all, and on a message's embeds.
MESSAGE_LIMIT = 2000
DESCRIPTION_LIMIT = 4096
FIELD_LIMIT = 1024
FIELDS_PER_EMBED = 25
EMBED_LIMIT = 6000
EMBEDS_PER_MESSAGE = 10


def fit(text: str, limit: int) -> str:
    """``text``, cut short to ``limit`` characters if it is longer."""
    return text if len(text) <= limit else f'{text[: limit - 1]}…'


def chunks(lines: Iterable[str], limit: int, most: int | None = None) -> list[str]:
    """``lines`` joined in chunks of at most ``limit`` characters, and of at
    most ``most`` lines; a line too long alone is cut short.
    """
    found: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        fitted = fit(line, limit)
        full = most is not None and len(current) == most
        if current and (full or size + 1 + len(fitted) > limit):
            found.append('\n'.join(current))
            current, size = [], 0
        size += len(fitted) + (1 if current else 0)
        current.append(fitted)
    if current:
        found.append('\n'.join(current))
    return found


def embed_pages(
    first: discord.Embed,
    fields: Iterable[tuple[str, list[str]]],
    more: Callable[[], discord.Embed],
    *,
    footer_room: int = 300,
) -> list[discord.Embed]:
    """``first``, and as many embeds made by ``more`` as ``fields`` need.

    Each field's lines go in one or more fields of at most 1024 characters,
    named '<name>, continued' after the first. An embed takes fields while it
    has fewer than 25 and keeps ``footer_room`` of its 6000 characters free.
    """
    pages = [first]
    for name, lines in fields:
        for index, value in enumerate(chunks(lines, FIELD_LIMIT)):
            field_name = name if index == 0 else f'{name}, continued'
            page = pages[-1]
            room = EMBED_LIMIT - footer_room - len(page)
            if (
                len(page.fields) == FIELDS_PER_EMBED
                or len(field_name) + len(value) > room
            ):
                page = more()
                pages.append(page)
            page.add_field(name=field_name, value=value, inline=False)
    return pages


def embed_batches(
    embeds: Sequence[discord.Embed], characters: int = EMBED_LIMIT
) -> list[list[discord.Embed]]:
    """``embeds`` in order, in batches that each fit in one message.

    A batch grows only while it holds at most 10 embeds of at most
    ``characters`` in all; 6000 is Discord's limit on one message.
    """
    batches: list[list[discord.Embed]] = []
    size = 0
    for embed in embeds:
        if (
            batches
            and len(batches[-1]) < EMBEDS_PER_MESSAGE
            and size + len(embed) <= characters
        ):
            batches[-1].append(embed)
            size += len(embed)
        else:
            batches.append([embed])
            size = len(embed)
    return batches


def embed_neutral(desc: object, color: int | None = None) -> discord.Embed:
    return discord.Embed(description=str(desc), color=color)


def embed_success(desc: object) -> discord.Embed:
    return discord.Embed(description=str(desc), color=_SUCCESS_GREEN)


def embed_alert(desc: object) -> discord.Embed:
    return discord.Embed(description=str(desc), color=_ALERT_AMBER)


def random_cf_color() -> int:
    return random.choice(_CF_COLORS)


def cf_color_embed(**kwargs: Any) -> discord.Embed:
    return discord.Embed(**kwargs, color=random_cf_color())


def set_same_cf_color(embeds: list[discord.Embed]) -> None:
    color = random_cf_color()
    for embed in embeds:
        embed.color = color


def attach_image(embed: discord.Embed, img_file: discord.File) -> None:
    embed.set_image(url=f'attachment://{img_file.filename}')


def bot_works_in(bot: object, guild_id: int | None) -> bool:
    """Whether the bot does anything in server ``guild_id``: its commands, and
    its work in the background there, such as reminders, rank updates, the
    starboard and KCPC's posts. So whether ALLOWED_GUILD_IDS lists the server,
    or lists none (``AccessService.guild_allowed``); outside a server
    (``guild_id`` None), no.

    TLE and KCPC both ask this, KCPC because it may not import the access
    service. A bot without the service, as in some tests, works anywhere.
    """
    access = getattr(bot, 'access', None)
    if access is None:
        return True
    return bool(access.guild_allowed(guild_id))


async def origin_works(bot: Any, origin_guild_id: int | None, user_id: int) -> bool:
    """Whether member ``user_id`` can still act in the server something was
    given in: the bot is in it, ALLOWED_GUILD_IDS doesn't leave it out, and
    they are a member of it. Not for something given before servers were
    recorded (``origin_guild_id`` None).

    A member missing from the bot's list of the server's members, which may
    not have loaded yet, as just after a restart, is asked about; if Discord
    can't say, they count as a member.
    """
    if origin_guild_id is None:
        return False
    guild = bot.get_guild(origin_guild_id)
    if guild is None or not bot_works_in(bot, origin_guild_id):
        return False
    if guild.get_member(user_id) is not None:
        return True
    try:
        await guild.fetch_member(user_id)
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True
    return True


async def elsewhere_refusal(
    bot: Any,
    origin_guild_id: int | None,
    guild_id: int | None,
    what: str,
    *,
    user_id: int,
) -> str | None:
    """Why ``what``, given in server ``origin_guild_id``, such as a gitgud
    challenge or a duel, can't be acted on in server ``guild_id`` for member
    ``user_id``; None if it can.

    It can in the server it was given in, and anywhere once they can't act
    there (``origin_works``): the bot no longer works there, or they left
    it. So it never gets stuck. And anywhere if it was given before servers
    were recorded.
    """
    if guild_id == origin_guild_id or not await origin_works(
        bot, origin_guild_id, user_id
    ):
        return None
    guild = bot.get_guild(origin_guild_id)
    name = markdown.escape(guild.name)
    return f'{what} was given in **{name}**. Use the command there.'


def set_author_footer(
    embed: discord.Embed, user: discord.Member | discord.User
) -> None:
    embed.set_footer(text=f'Requested by {user}', icon_url=user.display_avatar.url)


def get_role(guild: discord.Guild, role_identifier: str | int) -> discord.Role | None:
    """Look up a role by name (str) or ID (int)."""
    if isinstance(role_identifier, int):
        return guild.get_role(role_identifier)
    return discord.utils.get(guild.roles, name=role_identifier)


def has_role(member: discord.Member, role_identifier: str | int) -> bool:
    """Check if member has a role identified by name (str) or ID (int).

    The server's default role never counts. Every member has @everyone, whose
    ID is the server's and whose name is '@everyone', so a setting naming it
    would give its role to everyone. Its ID is compared, rather than asking
    ``Role.is_default``, which stand-ins for roles answer truthily.
    """
    everyone = member.guild.id
    return any(
        role.id != everyone and _is_role(role, role_identifier) for role in member.roles
    )


def _is_role(role: discord.Role, role_identifier: str | int) -> bool:
    if isinstance(role_identifier, int):
        return role.id == role_identifier
    return role.name == role_identifier


def _tle_roles(guild_id: int) -> list[tuple[str, str | int]]:
    """What each of TLE's own roles in server ``guild_id`` is for, and its
    name or id, as configured right now: in .env, then the staff roles the
    server chose (``staff_role_setting``). The developer role, an id, is
    there only when the bot has one.
    """
    roles: list[tuple[str, str | int]] = [
        ('admin', constants.TLE_ADMIN),
        ('moderator', constants.TLE_MODERATOR),
        ('trusted', constants.TLE_TRUSTED),
        ('purgatory', constants.TLE_PURGATORY),
    ]
    if constants.TLE_DEVELOPER is not None:
        roles.append(('developer', constants.TLE_DEVELOPER))
    roles += chosen_staff_roles(guild_id).items()
    return roles


def _tle_purpose(role: discord.Role) -> str | None:
    """What ``role`` is for, if it is one of TLE's own roles, such as 'admin'."""
    for purpose, configured in _tle_roles(role.guild.id):
        if _is_role(role, configured):
            return purpose
    return None


def only_role(guild: discord.Guild, role_identifier: str | int) -> discord.Role | None:
    """The role that ``role_identifier`` names, to give: by ID, or by name if
    exactly one role has it; never @everyone. None if there is none, or the
    name is shared, as the bot can't tell which is meant.
    """
    if isinstance(role_identifier, int):
        role = guild.get_role(role_identifier)
    else:
        named = [role for role in guild.roles if role.name == role_identifier]
        role = named[0] if len(named) == 1 else None
    if role is None or role.id == guild.id:
        return None
    return role


def shares_its_name(guild: discord.Guild, role_identifier: str | int) -> bool:
    """Whether ``role_identifier`` is a name that several roles have."""
    return (
        isinstance(role_identifier, str)
        and sum(role.name == role_identifier for role in guild.roles) > 1
    )


# The levels of TLE's staff roles that a server can choose a role for, and the
# setting in .env that gives each one until it does.
StaffLevel = Literal['admin', 'moderator', 'trusted']
STAFF_LEVELS: tuple[StaffLevel, ...] = ('admin', 'moderator', 'trusted')
STAFF_SETTINGS: dict[StaffLevel, str] = {
    'admin': 'TLE_ADMIN',
    'moderator': 'TLE_MODERATOR',
    'trusted': 'TLE_TRUSTED',
}


def _none_chosen(guild_id: int) -> Mapping[str, int | None]:
    return {}


# Each server's chosen staff roles by level, as ``GuildAccess.staff_roles``
# holds them. The access service, which stores them, puts its own lookup here.
_chosen_staff_roles: Callable[[int], Mapping[str, int | None]] = _none_chosen


def use_chosen_staff_roles(
    lookup: Callable[[int], Mapping[str, int | None]] | None,
) -> None:
    """Read each server's chosen staff roles with ``lookup``, which takes a
    server's ID; None, as at first, means no server chose any.
    """
    global _chosen_staff_roles
    _chosen_staff_roles = _none_chosen if lookup is None else lookup


def chosen_staff_roles(guild_id: int) -> dict[StaffLevel, int]:
    """The ID of the role server ``guild_id`` chose for each level it chose
    one for, and could read.
    """
    chosen = _chosen_staff_roles(guild_id)
    return {
        level: role_id
        for level in STAFF_LEVELS
        if (role_id := chosen.get(level)) is not None
    }


def staff_role_setting(guild_id: int, level: StaffLevel) -> str | int | None:
    """What gives ``level`` in server ``guild_id``: the ID of the role the
    server chose, or else the setting in .env (``constants``, read now), a
    role's ID or name. None if the server's choice couldn't be read, so that
    no role gives the level.
    """
    chosen = _chosen_staff_roles(guild_id)
    if level in chosen:
        return chosen[level]
    value: str | int = getattr(constants, STAFF_SETTINGS[level])
    return value


def staff_role(guild: discord.Guild, level: StaffLevel) -> discord.Role | None:
    """The role that gives ``level`` in ``guild``: the one it chose, or else
    the one that the setting in .env names (``only_role``). None if there is
    none, if several roles share the name, or if the choice couldn't be read.
    """
    setting = staff_role_setting(guild.id, level)
    if setting is None:
        return None
    return only_role(guild, setting)


def staff_role_shared(guild: discord.Guild, level: StaffLevel) -> bool:
    """Whether ``level`` in ``guild`` is left to a name in .env that several
    roles have, so that none of them gives it.
    """
    setting = staff_role_setting(guild.id, level)
    return setting is not None and shares_its_name(guild, setting)


def has_staff_role(member: discord.Member, level: StaffLevel) -> bool:
    """Whether ``member`` has the role that gives ``level`` in their server
    (``staff_role``).

    By name, it fails closed: if several roles have the name, none of them
    counts, as anyone who can create a role could add one. @everyone never
    counts.
    """
    setting = staff_role_setting(member.guild.id, level)
    if setting is None:
        return False
    if isinstance(setting, int):
        return has_role(member, setting)
    everyone = member.guild.id
    mine = {
        role.id for role in member.roles if role.name == setting and role.id != everyone
    }
    # A member's roles are among the server's; both count, so that a role
    # shared with another, wherever it is listed, gives nothing.
    named = mine | {
        role.id
        for role in member.guild.roles
        if role.name == setting and role.id != everyone
    }
    return len(mine) == 1 and len(named) == 1


# The permissions that moderate the server or act for it: a role the bot gives
# must grant none of them.
MODERATION = discord.Permissions(
    administrator=True,
    manage_guild=True,
    manage_roles=True,
    manage_channels=True,
    manage_messages=True,
    manage_webhooks=True,
    manage_nicknames=True,
    manage_events=True,
    manage_threads=True,
    kick_members=True,
    ban_members=True,
    moderate_members=True,
    mention_everyone=True,
    view_audit_log=True,
    mute_members=True,
    deafen_members=True,
    move_members=True,
    manage_expressions=True,
)


# Permissions that Discord names otherwise than their attributes in title
# case, under the attribute names that iterating ``discord.Permissions``
# gives (``read_messages``, not its alias ``view_channel``). Mention Everyone
# keeps its title case: Discord's name for it, 'Mention @everyone, @here, and
# All Roles', would read as several permissions in a list.
_DISCORD_PERMISSION_NAMES = {
    'create_instant_invite': 'Create Invite',
    'external_emojis': 'Use External Emojis',
    'external_stickers': 'Use External Stickers',
    'manage_guild': 'Manage Server',
    'moderate_members': 'Timeout Members',
    'read_messages': 'View Channel',
    'request_to_speak': 'Request to Speak',
    'send_messages_in_threads': 'Send Messages in Threads',
    'send_polls': 'Create Polls',
    'send_tts_messages': 'Send Text-to-Speech Messages',
    'stream': 'Video',
    'use_embedded_activities': 'Use Activities',
    'use_voice_activation': 'Use Voice Activity',
    'view_guild_insights': 'View Server Insights',
}


def permission_names(names: Iterable[str]) -> str:
    """Permissions, given as ``discord.Permissions`` attributes, as Discord
    names them: 'Embed Links', 'View Channel and Embed Links', or 'View
    Channel, Send Messages and Embed Links'; '' for none.
    """
    shown = [
        _DISCORD_PERMISSION_NAMES.get(name, name.replace('_', ' ').title())
        for name in names
    ]
    if len(shown) <= 1:
        return ''.join(shown)
    return f'{", ".join(shown[:-1])} and {shown[-1]}'


def missing_permissions(
    channel: discord.abc.GuildChannel | discord.Thread,
    member: discord.Member | discord.Role,
    names: Iterable[str],
) -> list[str]:
    """Those of ``names``, ``discord.Permissions`` attributes, that ``member``
    lacks in ``channel``, in their order. ``permission_names`` shows them.
    """
    permissions = channel.permissions_for(member)
    return [name for name in names if not getattr(permissions, name)]


@dataclasses.dataclass(frozen=True)
class RoleProblem:
    """Why the bot won't or can't give a role: ``text``, a short clause such
    as 'it is managed by Discord or an integration', and its ``kind``, for the
    fix to suggest.
    """

    kind: Literal['everyone', 'managed', 'above', 'staff', 'permissions', 'discord']
    text: str


# Why a role wasn't given or taken away, when Discord refused.
REFUSED_BY_DISCORD = (
    "Discord didn't let me: I need the Manage Roles permission, and my highest "
    'role must be above it'
)


class RoleRefused(Exception):
    """The bot didn't give ``role``, for ``problem``."""

    def __init__(self, role: discord.Role, problem: RoleProblem) -> None:
        super().__init__(problem.text)
        self.role = role
        self.problem = problem


def _staff_roles(guild_id: int) -> list[str | int]:
    """TLE's roles in server ``guild_id`` that decide what members may do, but
    the trusted role, which the bot gives: in .env, and those the server chose.
    """
    chosen = chosen_staff_roles(guild_id)
    roles: list[str | int | None] = [
        constants.TLE_ADMIN,
        constants.TLE_MODERATOR,
        constants.TLE_PURGATORY,
        constants.TLE_DEVELOPER,
        chosen.get('admin'),
        chosen.get('moderator'),
    ]
    return [role for role in roles if role is not None]


def grantable_problem(role: discord.Role, me: discord.Member) -> RoleProblem | None:
    """Why the bot must not give ``role``, or None if it may.

    ``me`` is the bot in the role's server. Refused are @everyone, roles
    managed by Discord or an integration, roles at or above the bot's highest
    role, TLE's admin, moderator, purgatory and developer roles, and roles
    that grant a moderation permission (``MODERATION``).
    """
    if role.id == role.guild.id:
        return RoleProblem('everyone', 'everyone has it already')
    if role.managed:
        return RoleProblem('managed', 'it is managed by Discord or an integration')
    if role >= me.top_role:
        return RoleProblem('above', 'it is not below my highest role')
    if any(_is_role(role, staff) for staff in _staff_roles(role.guild.id)):
        return RoleProblem('staff', 'the bot uses it to decide what members may do')
    granted = [
        name for name, value in role.permissions if value and getattr(MODERATION, name)
    ]
    if granted:
        return RoleProblem('permissions', f'it grants {permission_names(granted)}')
    return None


async def give_role(
    member: discord.Member,
    role: discord.Role,
    *,
    reason: str,
    self_service: bool = False,
) -> None:
    """Give ``member`` ``role``: the one way the bot gives a role.

    Raises ``RoleRefused``, naming the problem, if the bot must not give it
    (``grantable_problem``, and for a role members give themselves,
    ``self_assignable_problem`` too), if the bot lacks Manage Roles, or if
    Discord refuses.
    """
    me = role.guild.me
    problem = grantable_problem(role, me)
    if problem is None and self_service:
        text = self_assignable_problem(role, me)
        if text is not None:
            problem = RoleProblem('permissions', text)
    if problem is None and not me.guild_permissions.manage_roles:
        problem = RoleProblem('discord', 'I need the Manage Roles permission')
    if problem is not None:
        raise RoleRefused(role, problem)
    try:
        await member.add_roles(role, reason=reason)
    except discord.Forbidden as error:
        refused = RoleProblem('discord', REFUSED_BY_DISCORD)
        raise RoleRefused(role, refused) from error


def chosen_role_problem(role: discord.Role, me: discord.Member) -> RoleProblem | None:
    """Why ``role`` can't be the one the bot gives for a rank or for pings, or
    None: ``grantable_problem``, and any of TLE's roles, the trusted role
    included, which only its own commands give.
    """
    problem = grantable_problem(role, me)
    if problem is None and manageable_problem(role, me) is not None:
        problem = RoleProblem('staff', 'the bot uses it to decide what members may do')
    return problem


# Why a role isn't just for pings, as members see it: it is one of TLE's own.
TLE_ROLE_FOR_MEMBERS = 'the bot uses it to decide what members may do'


def pings_only_problem(role: discord.Role, *, detail: bool = False) -> str | None:
    """Why ``role`` isn't just for pings, so members must not give it to
    themselves, or None if it is.

    The one rule for every role members take themselves, in TLE and KCPC. A
    role just for pings is none of TLE's own roles (``tle.constants``, and
    the staff roles the server chose, read now), grants no permission that
    @everyone lacks, and changes no permissions in any channel: any other
    role changes what a member can do, as a server's member or verified role
    does. The reason is a short clause. With ``detail``, for admins, it says
    which of TLE's roles, which permissions or which channel, such as "it is
    TLE's admin role"; without, members may see it, so it never says which of
    TLE's roles the role is.

    Whether the role is a Codeforces rank's, chosen for a rank or named
    after one, is ``bot_roles.purpose_problem``, which reads the database.
    """
    purpose = _tle_purpose(role)
    if purpose is not None:
        return f"it is TLE's {purpose} role" if detail else TLE_ROLE_FOR_MEMBERS
    everyone = role.guild.default_role.permissions
    extra = discord.Permissions(role.permissions.value & ~everyone.value)
    # The raw bits decide: discord.py names only the permissions it knows,
    # and one Discord added since still changes what a member can do.
    if extra.value:
        granted = [name for name, value in extra if value]
        if detail and granted:
            return f'it grants {permission_names(granted)}'
        return 'it grants permissions beyond what everyone has'
    for channel in role.guild.channels:
        if not channel.overwrites_for(role).is_empty():
            if detail:
                return f'it changes what members can do in {channel.mention}'
            return 'some channels set permissions for it'
    return None


def self_assignable_problem(role: discord.Role, me: discord.Member) -> str | None:
    """Why self-service commands must not hand out ``role``, or None if they may.

    ``me`` is the bot in the role's server. The reason is a short clause,
    e.g. 'everyone has it already', that members may see. Refused are the
    roles the bot must not manage (``manageable_problem``: @everyone, managed
    roles, roles not below the bot's highest, TLE's own) and roles not just
    for pings (``pings_only_problem``).
    """
    return manageable_problem(role, me) or pings_only_problem(role)


def self_removable_problem(role: discord.Role, me: discord.Member) -> str | None:
    """Why self-service commands must not take ``role`` away, or None if they may.

    Losing a role lowers a member's rights, unless a channel denies the role
    a permission, or the role is one of TLE's, such as purgatory. So a role
    with permissions beyond @everyone's, or that channels only allow more, may
    be taken away though it may not be handed out (``self_assignable_problem``).
    Refused are @everyone, roles managed by Discord or an integration, roles
    at or above the bot's highest role, TLE's roles, and roles that a channel
    denies a permission.
    """
    problem = manageable_problem(role, me)
    if problem is not None:
        return problem
    if any(
        channel.overwrites_for(role).pair()[1].value for channel in role.guild.channels
    ):
        return 'some channels deny it permissions'
    return None


def manageable_problem(role: discord.Role, me: discord.Member) -> str | None:
    """Why the bot must not change who has ``role`` at all, or None: it is
    @everyone, managed, not below the bot's highest role, or one of TLE's.
    """
    if role.is_default():
        return 'everyone has it already'
    if role.managed:
        return 'it is managed by Discord or an integration'
    if role >= me.top_role:
        return 'it is not below my highest role'
    if _tle_purpose(role) is not None:
        return TLE_ROLE_FOR_MEMBERS
    return None


async def button_allowed(interaction: discord.Interaction, command: str) -> bool:
    """Whether the access rules let the member press a button of ``command``,
    such as 'duel accept'; if not, the access service has told them why.

    A bot without an access service lets every press through.
    """
    access = getattr(interaction.client, 'access', None)
    if access is None:
        return True
    return bool(await access.component_allowed(interaction, command))


def _interaction(ctx: commands.Context[Any]) -> discord.Interaction | None:
    """The interaction of a slash command's context; None for a prefix one."""
    # getattr: not every stand-in for a context has the attribute.
    interaction: discord.Interaction | None = getattr(ctx, 'interaction', None)
    return interaction


def _expired(ctx: commands.Context[Any]) -> bool:
    """Whether ``ctx`` belongs to an interaction that has expired.

    discord.py then sends a reply as a message in the channel, for everyone to
    see, so error replies are dropped instead. Only a real True from
    ``is_expired`` counts.
    """
    interaction = _interaction(ctx)
    return interaction is not None and interaction.is_expired() is True


async def _reply(
    ctx: commands.Context[Any], message: object, *, delete_after: float | None = None
) -> None:
    """Answer a command error in an alert embed, privately on slash.

    Nothing is sent once the interaction has expired, and a reply that fails
    is only logged: it must not raise a second error from an error handler.
    """
    if _expired(ctx):
        logger.info(
            'Dropped the reply to the error in command %s: the interaction expired',
            ctx.command,
        )
        return
    embed = embed_alert(message)
    try:
        if delete_after is None:
            await ctx.send(embed=embed, ephemeral=True)
        else:
            await ctx.send(embed=embed, ephemeral=True, delete_after=delete_after)
    except PrivateAnswerExpired:
        logger.info(
            'Dropped the reply to the error in command %s: the interaction expired',
            ctx.command,
        )
    except discord.HTTPException as exc:
        logger.warning(
            'Could not reply to the error in command %s: %s', ctx.command, exc
        )


def send_error_if(*error_cls: type[Exception]) -> Callable[..., Any]:
    """Decorator for `cog_command_error` methods.

    Decorated methods answer the error privately in an alert embed when the
    error is an instance of one of the specified errors, otherwise the wrapped
    function is invoked. An error whose ``costs_no_wait`` is true, such as a
    refused argument, also gives back the use the command's cooldown counted.
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        async def wrapper(cog: Any, ctx: commands.Context, error: Exception) -> None:
            if isinstance(error, error_cls):
                # First, so that bot_error_handler never adds a second reply,
                # even if this one fails.
                mark_handled(error)
                if getattr(error, 'costs_no_wait', False):
                    # Refused before Codeforces was asked: a mistyped argument
                    # shouldn't hold the member back.
                    undo_cooldown(ctx)
                await _reply(ctx, error)
            else:
                await func(cog, ctx, error)

        return wrapper

    return decorator


class _OnceInServer(commands.MaxConcurrency):
    """discord.py's max_concurrency, once at a time in a server, that gives
    back only a place it gave.

    The slash form of a hybrid command gives its place back after it ends,
    even when it was refused, or already gave it back (discord.py 2.7): each
    refusal would then let another run alongside the one running. Places are
    kept by the message, which every give-back names.
    """

    __slots__ = ('_holding',)

    def __init__(self, number: int, *, per: commands.BucketType, wait: bool) -> None:
        super().__init__(number, per=per, wait=wait)
        self._holding: set[int] = set()

    @staticmethod
    def _holder(message: Any) -> int:
        """What holds a place: the message, whether given or its context."""
        return id(message.message if isinstance(message, commands.Context) else message)

    async def acquire(self, message: Any) -> None:
        await super().acquire(message)
        self._holding.add(self._holder(message))

    async def release(self, message: Any) -> None:
        holder = self._holder(message)
        if holder not in self._holding:
            return
        self._holding.discard(holder)
        await super().release(message)


def once_at_a_time_in_server() -> Callable[[Any], Any]:
    """A command decorator: the command runs once at a time in each server.
    One used meanwhile is refused with ``commands.MaxConcurrencyReached``,
    before its cooldown counts, and bot_error_handler answers it with
    ALREADY_RUNNING_MESSAGE.
    """

    def decorator(func: Any) -> Any:
        limit = _OnceInServer(1, per=commands.BucketType.guild, wait=False)
        if isinstance(func, commands.Command):
            func._max_concurrency = limit
        else:
            func.__commands_max_concurrency__ = limit
        return func

    return decorator


def undo_cooldown(ctx: commands.Context[Any]) -> None:
    """Give back the use of ``ctx``'s command that its cooldown counted.

    For a refusal that cost the bot nothing, such as one that comes before any
    request to Codeforces: a cooldown keeps heavy commands from asking too
    often, so a mistake shouldn't hold the member back, nor, for a cooldown
    shared by the server, everyone else.
    """
    if ctx.command is not None:
        ctx.command.reset_cooldown(ctx)


def _called_as(ctx: commands.Context[Any]) -> str:
    """How the member calls the command: ``/a b`` on slash, else ``;a b``.

    On slash it is the command the member picked, e.g. ``/clist show`` for the
    group ``clist``.
    """
    interaction = _interaction(ctx)
    command = ctx.command if interaction is None else interaction.command or ctx.command
    name = ctx.invoked_with or '' if command is None else command.qualified_name
    return f'{";" if interaction is None else "/"}{name}'


async def _refuse(ctx: commands.Context[Any], denied: AccessDenied) -> None:
    """Send an access refusal: private on slash, short-lived and rare on prefix."""
    guild_id = ctx.guild.id if ctx.guild is not None else None
    if denied.silent:
        logger.debug(
            'Refused command %s to member %s in guild %s silently',
            ctx.command,
            ctx.author.id,
            guild_id,
        )
        return
    text = denied.text or NOT_ALLOWED_MESSAGE
    if _interaction(ctx) is not None:
        await _reply(ctx, text)
    elif refusal_throttle.allow((guild_id, ctx.author.id)):
        delete_after = denied.delete_after
        if delete_after is None:
            delete_after = REFUSAL_DELETE_AFTER
        await _reply(ctx, text, delete_after=delete_after)
    else:
        logger.debug(
            'Refused command %s to member %s in guild %s again, without a reply',
            ctx.command,
            ctx.author.id,
            guild_id,
        )


# discord.py's texts for arguments it can't convert repeat what was typed, with
# its formatting: the bot's say the same, and show it as typed.
_NOT_FOUND = (
    (commands.MemberNotFound, 'No member of this server is called {}.'),
    (commands.UserNotFound, "I can't find the user {}."),
    (commands.ThreadNotFound, "I can't find the thread {} here."),
    (commands.ChannelNotFound, "I can't find the channel {} here."),
    (commands.RoleNotFound, "I can't find the role {} here."),
    (commands.MessageNotFound, "I can't find the message {}."),
    (commands.GuildNotFound, "I can't find the server {}."),
    (commands.GuildStickerNotFound, "I can't find the sticker {}."),
    (commands.ScheduledEventNotFound, "I can't find the event {}."),
    (commands.EmojiNotFound, "I can't find the emoji {} here."),
    (commands.PartialEmojiConversionFailure, '{} is not an emoji.'),
    (commands.BadColourArgument, '{} is not a colour.'),
    (commands.BadInviteArgument, '{} is not an invite.'),
    (commands.BadBoolArgument, 'Use yes or no, not {}.'),
)
# The most of a typed argument that a reply repeats.
_SHOWN_ARGUMENT = 50


EMPTY_MEMBER_MESSAGE = 'Name a member: give their name, mention or ID, not `""`.'


def _empty_member_name(error: Exception) -> bool:
    """Whether ``error`` is discord.py's, as it looked a member up by an
    empty name, typed as ``""``: Discord refuses to search for one.
    """
    return (
        isinstance(error, commands.ConversionError)
        and isinstance(error.converter, type)
        and issubclass(error.converter, commands.MemberConverter)
        and isinstance(error.original, ValueError)
    )


def input_error_text(error: commands.UserInputError) -> str:
    """What to tell the member about ``error``, a mistake in what they typed."""
    if (
        isinstance(error, commands.RangeError)
        and isinstance(error.value, (int, float))
        and error.minimum is not None
        and error.maximum is not None
    ):
        return f'Give a number from {error.minimum} to {error.maximum}.'
    for error_type, text in _NOT_FOUND:
        if isinstance(error, error_type):
            typed = str(error.argument)
            if len(typed) > _SHOWN_ARGUMENT:
                typed = f'{typed[: _SHOWN_ARGUMENT - 1]}…'
            return text.format(markdown.code(typed))
    return str(error)


# A server channel that holds messages, which the bot can post and delete.
MessageChannel = (
    discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.Thread
)


def message_channel(channel: object) -> MessageChannel | None:
    """``channel``, if it holds messages; else None, as for a forum or a
    category, or no channel."""
    if isinstance(
        channel,
        (
            discord.TextChannel,
            discord.VoiceChannel,
            discord.StageChannel,
            discord.Thread,
        ),
    ):
        return channel
    return None


def mark_handled(error: BaseException) -> None:
    """Mark ``error`` as answered, so ``bot_error_handler`` adds no reply."""
    cast(Any, error).handled = True


def disable_items(view: discord.ui.View) -> None:
    """Grey out each button and menu of ``view``."""
    for item in view.children:
        if isinstance(item, (discord.ui.Button, BaseSelect)):
            item.disabled = True


async def bot_error_handler(ctx: commands.Context, exception: Exception) -> None:
    if getattr(exception, 'handled', False):
        # Errors already handled in cogs should have .handled = True
        return

    if isinstance(exception, db.DatabaseDisabledError):
        await _reply(
            ctx, 'Sorry, the database is not available. Some features are disabled.'
        )
    elif isinstance(exception, commands.NoPrivateMessage):
        await _reply(ctx, PRIVATE_MESSAGES_MESSAGE)
    elif isinstance(exception, commands.DisabledCommand):
        await _reply(ctx, 'Sorry, this command is temporarily disabled')
    elif isinstance(exception, AccessDenied):
        await _refuse(ctx, exception)
    elif isinstance(exception, PrivateAnswerExpired):
        logger.info(
            'Dropped the private answer to command %s: the interaction expired',
            ctx.command,
        )
    elif isinstance(exception, commands.CommandOnCooldown):
        seconds = max(1, math.ceil(exception.retry_after))
        unit = 'second' if seconds == 1 else 'seconds'
        text = f'You can use `{_called_as(ctx)}` again in {seconds} {unit}.'
        if _interaction(ctx) is None:
            # Gone when the command can be used again.
            await _reply(ctx, text, delete_after=exception.retry_after)
        else:
            await _reply(ctx, text)
    elif isinstance(exception, commands.MaxConcurrencyReached):
        if _interaction(ctx) is None:
            # The channel sees it, so it goes as a refusal does.
            await _reply(
                ctx, ALREADY_RUNNING_MESSAGE, delete_after=REFUSAL_DELETE_AFTER
            )
        else:
            await _reply(ctx, ALREADY_RUNNING_MESSAGE)
    elif isinstance(exception, commands.UserInputError):
        await _reply(ctx, input_error_text(exception))
    elif _empty_member_name(exception):
        await _reply(ctx, EMPTY_MEMBER_MESSAGE)
    elif isinstance(exception, cf.CodeforcesApiError):
        if isinstance(exception, cf.CodeforcesBusyError):
            # Codeforces wasn't asked: the member may try again in a minute,
            # as it says, whatever the command's cooldown.
            undo_cooldown(ctx)
        await _reply(ctx, exception)
    elif isinstance(exception, commands.CommandNotFound):
        logger.debug('Ignoring unknown command %r', ctx.invoked_with)
    elif isinstance(exception, commands.CheckFailure):
        # Their own messages, e.g. MissingRole's, can name roles and ids.
        await _reply(ctx, NOT_ALLOWED_MESSAGE)
    else:
        msg = 'Ignoring exception in command {}:'.format(ctx.command)
        exc_info = type(exception), exception, exception.__traceback__
        extra = {
            'message_content': ctx.message.content,
            'jump_url': ctx.message.jump_url,
        }
        logger.exception(msg, exc_info=exc_info, extra=extra)
        await _reply(ctx, UNEXPECTED_ERROR_MESSAGE)


def once(func: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator that wraps a coroutine such that it is executed only once."""
    first = True

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> None:
        nonlocal first
        if first:
            first = False
            await func(*args, **kwargs)

    return wrapper


def presence_candidates(bot: Any) -> list[discord.Member]:
    """The members whose names the bot's status may show.

    Members in purgatory are left out, and so are the members of servers the
    bot's access service doesn't allow (``guild_allowed``). Without an access
    service, every server counts.
    """
    access = getattr(bot, 'access', None)
    return [
        member
        for member in bot.get_all_members()
        if (access is None or access.guild_allowed(member.guild.id))
        and not has_role(member, constants.TLE_PURGATORY)
    ]


async def presence(bot: Any) -> None:
    # Imported here: at module level, importing this module before
    # codeforces_common fails on the import cycle tasks -> codeforces_common
    # -> cache -> tasks.
    from tle.util import tasks

    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.listening, name='your commands'
        )
    )
    await asyncio.sleep(60)

    @tasks.task(name='OrzUpdate', waiter=tasks.Waiter.fixed_delay(10 * 60))
    async def presence_task(_: Any) -> None:
        candidates = presence_candidates(bot)
        if not candidates:
            return
        target = random.choice(candidates)
        await bot.change_presence(
            activity=discord.Game(name=f'{target.display_name} orz')
        )

    presence_task.start()
