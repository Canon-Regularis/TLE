"""Tests for TLE's Contests cog (tle.cogs.contests): contest reminders,
ranklists and rated virtual contests.

Commands run by calling their callbacks, as discord.py does once it has parsed
the arguments, with a real in-memory user database (the ``user_db`` fixture)
and, where channels matter, a real access service. Discord itself (contexts,
the server, its channels and members) is mocked, but roles are real
``discord.Role`` objects, so that the checks of which roles members may give
themselves run as they do in a server. The rated virtual contest watcher runs
one tick at a time, on the test's clock, with Codeforces' submissions and the
ranklist cache's standings faked.
"""

import asyncio
import datetime as dt
import itertools
import json
import logging
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, call

import discord
import pytest
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.dbfaults import fails_cleanly_at_every_statement
from tle import constants
from tle.__main__ import TLEBot
from tle.access.cog import RATED_VC_STAFF_WARNING, RATED_VC_WARNING
from tle.access.help import describe_cooldown
from tle.access.rules import Limit
from tle.access.service import AccessService
from tle.access.settings import GuildAccess
from tle.cogs import contests
from tle.cogs.contests import (
    RANKLIST_LISTED_NOTE,
    RANKLIST_OFFICIAL_NOTE,
    RANKLIST_PREDICTED_NOTE,
    RATED_VC_ALL_BUSY_TEXT,
    RATED_VC_ALREADY_LEFT_TEXT,
    RATED_VC_BUSY_TEXT,
    RATED_VC_CHANNEL_SET_TEXT,
    RATED_VC_CHECKING_TEXT,
    RATED_VC_CLOSED_TEXT,
    RATED_VC_CODEFORCES_TEXT,
    RATED_VC_ENDED_TEXT,
    RATED_VC_FULL_TEXT,
    RATED_VC_JOINED_TEXT,
    RATED_VC_LEFT_LATE_TEXT,
    RATED_VC_LEFT_SIGNUP_TEXT,
    RATED_VC_LEFT_TEXT,
    RATED_VC_NAMES_TEXT,
    RATED_VC_NOBODY_TEXT,
    RATED_VC_NOTHING_TO_LEAVE_TEXT,
    RATED_VC_NOT_IN_TEXT,
    RATED_VC_NOT_JOINED_TEXT,
    RATED_VC_NO_HANDLE_TEXT,
    RATED_VC_OTHER_SIGNUP_TEXT,
    RATED_VC_RESULTS_FOOTER,
    RATED_VC_SIGNUP_OPEN_TEXT,
    RATED_VC_START_TEXT,
    RATED_VC_VISITED_TEXT,
    UNASSIGNABLE_REMINDER_ROLE_TEXT,
    UNLISTED_NOTE,
    UNSCORABLE_RATED_VC_TEXT,
    UNSUITABLE_REMINDER_ROLE_TEXT,
    VC_RANKLIST_NOTE,
    ContestCogError,
    Contests,
    RatedVcLeaveView,
    _SignUp,
)
from tle.config import Settings
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    events,
    graph_common as gc,
    tasks,
)
from tle.util.cache import ContestNotFound, RanklistNotMonitored
from tle.util.codeforces_api import (
    Contest,
    Member,
    Party,
    Problem,
    ProblemResult,
    RanklistRow,
    RatingChange,
    Submission,
)
from tle.util.db.user_db_conn import ResultsPost, UserDbConn
from tle.util.discord_common import NOT_IN_A_THREAD_MESSAGE
from tle.util.ranklist import Ranklist, virtual

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
BOT_CHANNEL_ID = 1_200_000_000_000_000_001
STAFF_CHANNEL_ID = 1_200_000_000_000_000_010
GENERAL_ID = 1_200_000_000_000_000_020  # neither a bot channel nor the staff channel
THREAD_ID = 1_200_000_000_000_000_030
PINGS_ROLE_ID = 1_300_000_000_000_000_001
OTHER_ROLE_ID = 1_300_000_000_000_000_002
BOT_ROLE_ID = 1_300_000_000_000_000_009
MEMBER_ID = 1_400_000_000_000_000_001
OTHER_ID = 1_400_000_000_000_000_002
THIRD_ID = 1_400_000_000_000_000_003
CONTEST_ID = 1950
CONTEST_NAME = 'Codeforces Round 1950'
# The bot's highest role is at this position.
BOT_POSITION = 10
EVERYONE = discord.Permissions(
    view_channel=True, send_messages=True, read_message_history=True
)
MORE_THAN_EVERYONE = EVERYONE | discord.Permissions(manage_messages=True)
# Why discord_common.self_assignable_problem refuses a role.
TLE_ROLE = 'the bot uses it to decide what members may do'
EXTRA_PERMISSIONS = 'it grants permissions beyond what everyone has'
TOO_HIGH = 'it is not below my highest role'
WAIT_TEXT = 'Generating ranklist, please wait...'


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by name, and no developer role, whatever the environment says."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_PURGATORY', 'Purgatory')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


def make_role(
    guild: MagicMock,
    role_id: int,
    name: str,
    *,
    position: int = 3,
    permissions: discord.Permissions = EVERYONE,
) -> discord.Role:
    """A role that anyone may mention, in ``guild``."""
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={
            'id': role_id,
            'name': name,
            'position': position,
            'permissions': str(permissions.value),
            'mentionable': True,
        },
    )


@pytest.fixture
def roles() -> dict[int, discord.Role]:
    """The server's roles by id, which ``Guild.get_role`` reads."""
    return {}


@pytest.fixture
def guild(roles: dict[int, discord.Role]) -> MagicMock:
    """The server: @everyone may read and talk, no channel sets permissions
    for a role, and the bot's highest role is at BOT_POSITION.
    """
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.unavailable = False
    guild.default_role = make_role(
        guild, GUILD_ID, '@everyone', position=0, permissions=EVERYONE
    )
    guild.channels = []
    guild.me = MagicMock(spec=discord.Member)
    guild.me.top_role = make_role(guild, BOT_ROLE_ID, 'TLE', position=BOT_POSITION)
    guild.get_role.side_effect = roles.get
    return guild


@pytest.fixture
def pings_role(guild: MagicMock, roles: dict[int, discord.Role]) -> discord.Role:
    """A role just for pings: below the bot, granting nothing more."""
    role = make_role(guild, PINGS_ROLE_ID, 'Contest pings')
    roles[role.id] = role
    return role


def make_member(*held: discord.Role) -> MagicMock:
    """A member of the server, holding ``held``."""
    member = MagicMock(spec=discord.Member, id=MEMBER_ID)
    member.display_name = 'Alice'
    member.mention = f'<@{MEMBER_ID}>'
    member.roles = list(held)
    member.add_roles = AsyncMock()
    member.remove_roles = AsyncMock()
    return member


def make_channel(channel_id: int) -> MagicMock:
    """A text channel; posts in it are recorded."""
    channel = MagicMock(spec=discord.TextChannel, id=channel_id)
    channel.mention = f'<#{channel_id}>'
    channel.send = AsyncMock()
    return channel


def make_thread(parent_id: int) -> MagicMock:
    """A thread in the channel ``parent_id``."""
    thread = MagicMock(spec=discord.Thread, id=THREAD_ID, parent_id=parent_id)
    thread.mention = f'<#{THREAD_ID}>'
    return thread


def make_ctx(guild: MagicMock, channel: MagicMock, author: MagicMock) -> MagicMock:
    """The context of a command ``author`` uses in ``channel``; its replies are
    recorded, and each is a message that can be deleted. Its command records
    whether the use its cooldown counted is given back.
    """
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    ctx.channel = channel
    ctx.author = author
    ctx.command = MagicMock(spec=commands.Command)
    reply = MagicMock(spec=discord.Message)
    reply.delete = AsyncMock()
    ctx.send = AsyncMock(return_value=reply)
    return ctx


def sent_embed(ctx: MagicMock) -> discord.Embed:
    """The embed of the one reply to ``ctx``."""
    ctx.send.assert_awaited_once()
    embed = ctx.send.await_args.kwargs['embed']
    assert isinstance(embed, discord.Embed)
    return embed


@pytest.fixture
def bot(user_db: UserDbConn) -> MagicMock:
    """TLE's bot, without an access service until a test gives it one."""
    bot = MagicMock(spec=commands.Bot)
    bot.user_db = user_db
    bot.cf_cache = MagicMock()
    return bot


@pytest.fixture
async def cog(bot: MagicMock) -> AsyncIterator[Contests]:
    cog = Contests(bot)
    yield cog
    # Its sign-ups' tasks end with it.
    await cog.cog_unload()


@pytest.fixture
async def access(bot: MagicMock) -> AccessService:
    """The bot's access service, in a server with a bot channel and a staff
    channel; its settings are kept in memory.
    """
    # Nobody owns it: the access rules alone decide.
    bot.owner_id, bot.owner_ids = None, set()
    service = AccessService(bot)
    settings = GuildAccess(frozenset({BOT_CHANNEL_ID}), STAFF_CHANNEL_ID)
    await service.change(GUILD_ID, lambda _: settings)
    bot.access = service
    return service


def make_contest(phase: str) -> Contest:
    return Contest(
        id=CONTEST_ID,
        name=CONTEST_NAME,
        startTimeSeconds=1_000_000,
        durationSeconds=7200,
        type='CF',
        phase=phase,
        preparedBy=None,
    )


def watermelon(contest: Contest) -> Problem:
    """The problem A of ``contest``."""
    return Problem(
        contestId=contest.id,
        problemsetName=None,
        index='A',
        name='Watermelon',
        type='PROGRAMMING',
        points=500.0,
        rating=800,
        tags=[],
    )


def make_ranklist(contest: Contest, handle: str) -> Ranklist:
    """The standings of ``contest``, which ``handle`` won with problem A."""
    problem = watermelon(contest)
    party = Party(
        contestId=contest.id,
        members=[Member(handle=handle)],
        participantType='CONTESTANT',
        teamId=None,
        teamName=None,
        ghost=False,
        room=None,
        startTimeSeconds=None,
    )
    result = ProblemResult(
        points=500.0,
        penalty=None,
        rejectedAttemptCount=0,
        type='FINAL',
        bestSubmissionTimeSeconds=600,
    )
    row = RanklistRow(
        party=party, rank=1, points=500.0, penalty=0, problemResults=[result]
    )
    return Ranklist(contest, [problem], [row], 0.0, is_rated=False)


# The access rules decide


def test_the_access_rules_alone_decide_who_may_use_each_command(
    cog: Contests,
) -> None:
    # A role check of a command's own would refuse admins by Manage Server,
    # whom the rules let in, and /help would offer them the command all the
    # same.
    checked = {
        command.qualified_name: command.checks
        for command in cog.walk_commands()
        if command.checks
    }

    assert checked == {}


def test_heavy_commands_have_cooldowns(cog: Contests) -> None:
    cooldowns = {
        command.qualified_name: describe_cooldown(command)
        for command in cog.walk_commands()
        if command.cooldown is not None
    }

    assert cooldowns == {
        'ranklist': 'Once every 30 seconds in this server',
        'ratedvc': 'Once every minute for each member',
        'vcrating': 'Once every 20 seconds for each member',
    }


# Contest reminders


async def test_a_contest_reminder_pings_its_role_and_nobody_else(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: 'FakeClock',
    reminder_channel: MagicMock,
    pings_role: discord.Role,
) -> None:
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    channel = reminder_channel
    channel.send.assert_awaited_once_with(
        pings_role.mention, embed=ANY, allowed_mentions=ANY, nonce=ANY
    )
    embed = channel.send.await_args.kwargs['embed']
    assert embed.description == 'About to start in 1 hr'
    # Discord gets the bot's own allowed mentions, which ping no role, with
    # the message's laid over them.
    bot = TLEBot(
        nodb=True,
        settings=Settings(),
        command_prefix=';',
        intents=discord.Intents.none(),
    )
    assert bot.allowed_mentions is not None
    mentions = channel.send.await_args.kwargs['allowed_mentions']
    payload = bot.allowed_mentions.merge(mentions).to_dict()
    assert payload == {'parse': [], 'roles': [PINGS_ROLE_ID]}


async def test_remind_here_sets_reminders_up_in_this_channel(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).here.callback(cog, ctx, pings_role, 10, 60)

    settings = await user_db.get_reminder_settings(GUILD_ID)
    assert settings is not None
    channel_id, role_id, before = settings
    assert (int(channel_id), int(role_id)) == (BOT_CHANNEL_ID, PINGS_ROLE_ID)
    assert json.loads(before) == [60, 10]
    assert sent_embed(ctx).description == (
        'Reminder settings saved. `/remind settings` shows them.'
    )


@pytest.mark.parametrize(
    'before',
    [(), (0,), (60, -5), (contests.MAX_REMINDER_MINUTES + 1,), (10, int('9' * 400))],
)
async def test_remind_here_refuses_a_time_it_cannot_post_at(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    before: tuple[int, ...],
) -> None:
    # A time of hundreds of digits overflowed the float that schedules it.
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, pings_role, *before)

    assert str(refused.value) == (
        'Give one or more times to post reminders, each a number of minutes '
        'from 1 to 43200 (30 days).'
    )
    assert await user_db.get_reminder_settings(GUILD_ID) is None


async def test_remind_here_takes_a_reminder_30_days_before(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).here.callback(cog, ctx, pings_role, 1, 43200)

    settings = await user_db.get_reminder_settings(GUILD_ID)
    assert settings is not None
    assert json.loads(settings[2]) == [43200, 1]


async def test_remind_here_refuses_a_thread(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    # Once the thread closed, /remind settings said the channel no longer
    # exists, and every reminder failed.
    ctx = make_ctx(guild, make_thread(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, pings_role, 10, 60)

    assert str(refused.value) == NOT_IN_A_THREAD_MESSAGE
    assert await user_db.get_reminder_settings(GUILD_ID) is None
    ctx.send.assert_not_awaited()


def tle_role(guild: MagicMock) -> discord.Role:
    return make_role(guild, OTHER_ROLE_ID, 'Admin')


def role_with_permissions(guild: MagicMock) -> discord.Role:
    return make_role(guild, OTHER_ROLE_ID, 'Helpers', permissions=MORE_THAN_EVERYONE)


def role_above_the_bot(guild: MagicMock) -> discord.Role:
    return make_role(guild, OTHER_ROLE_ID, 'Seniors', position=BOT_POSITION + 1)


def everyone_role(guild: MagicMock) -> discord.Role:
    return guild.default_role  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ('make', 'problem'),
    [
        (tle_role, TLE_ROLE),
        (role_with_permissions, EXTRA_PERMISSIONS),
        (role_above_the_bot, TOO_HIGH),
        (everyone_role, 'everyone has it already'),
    ],
    ids=['a TLE role', 'a role with permissions', 'a role above the bot', 'everyone'],
)
async def test_remind_here_refuses_a_role_the_bot_must_not_hand_out(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    make: Callable[[MagicMock], discord.Role],
    problem: str,
) -> None:
    # Members give themselves the reminder role with /remind on.
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, make(guild), 60)

    assert str(refused.value) == UNSUITABLE_REMINDER_ROLE_TEXT.format(problem=problem)
    assert await user_db.get_reminder_settings(GUILD_ID) is None
    ctx.send.assert_not_awaited()


async def test_remind_on_gives_you_the_reminder_role(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, '[60]')
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).on.callback(cog, ctx)

    member.add_roles.assert_awaited_once_with(pings_role, reason=ANY)


@pytest.mark.parametrize('command', ['on', 'off'])
async def test_remind_on_and_off_need_you_still_in_the_server(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    command: str,
) -> None:
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, '[60]')
    # A slash command run just after leaving: discord.py gives a User.
    user = MagicMock(spec=discord.User, id=MEMBER_ID)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), user)

    with pytest.raises(ContestCogError, match='no longer a member'):
        await getattr(type(cog), command).callback(cog, ctx)

    ctx.send.assert_not_awaited()


@pytest.mark.parametrize(
    ('make', 'problem'),
    [(role_with_permissions, EXTRA_PERMISSIONS), (tle_role, TLE_ROLE)],
    ids=['it gained permissions', 'a TLE role'],
)
async def test_remind_on_checks_the_reminder_role_every_time(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[[MagicMock], discord.Role],
    problem: str,
) -> None:
    # The role an admin chose has changed since, or was chosen before the
    # bot checked roles.
    role = make(guild)
    roles[role.id] = role
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    with pytest.raises(ContestCogError) as refused:
        await type(cog).on.callback(cog, ctx)

    assert str(refused.value) == UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=problem)
    member.add_roles.assert_not_awaited()


def purgatory_role(guild: MagicMock) -> discord.Role:
    return make_role(guild, OTHER_ROLE_ID, 'Purgatory')


def role_with_overwrite(
    guild: MagicMock, overwrite: discord.PermissionOverwrite
) -> discord.Role:
    """A role that a channel of ``guild`` sets ``overwrite`` for."""
    role = make_role(guild, OTHER_ROLE_ID, 'Muted')
    channel = MagicMock(spec=discord.TextChannel)
    channel.overwrites_for.side_effect = lambda target: (
        overwrite if target is role else discord.PermissionOverwrite()
    )
    guild.channels.append(channel)
    return role


def role_a_channel_denies(guild: MagicMock) -> discord.Role:
    return role_with_overwrite(guild, discord.PermissionOverwrite(send_messages=False))


def role_a_channel_allows(guild: MagicMock) -> discord.Role:
    return role_with_overwrite(guild, discord.PermissionOverwrite(view_channel=True))


@pytest.mark.parametrize(
    ('make', 'problem'),
    [
        (purgatory_role, TLE_ROLE),
        (tle_role, TLE_ROLE),
        (role_a_channel_denies, 'some channels deny it permissions'),
        (role_above_the_bot, TOO_HIGH),
    ],
    ids=['purgatory', 'a TLE role', 'a channel denies it', 'a role above the bot'],
)
async def test_remind_off_refuses_a_role_whose_loss_could_raise_your_rights(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[[MagicMock], discord.Role],
    problem: str,
) -> None:
    role = make(guild)
    roles[role.id] = role
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member(role)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    with pytest.raises(ContestCogError) as refused:
        await type(cog).off.callback(cog, ctx)

    assert str(refused.value) == UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=problem)
    member.remove_roles.assert_not_awaited()


@pytest.mark.parametrize(
    'make',
    [role_with_permissions, role_a_channel_allows],
    ids=['it gained permissions', 'a channel allows it more'],
)
async def test_remind_off_takes_away_a_role_whose_loss_only_lowers_your_rights(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[[MagicMock], discord.Role],
) -> None:
    # It can't be handed out any more, but the pings must still stop.
    role = make(guild)
    roles[role.id] = role
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member(role)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).off.callback(cog, ctx)

    member.remove_roles.assert_awaited_once_with(role, reason=ANY)
    assert sent_embed(ctx).description == (
        'Successfully unsubscribed from contest reminders'
    )


async def test_remind_off_without_the_role_says_so_whatever_the_role(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
) -> None:
    role = tle_role(guild)
    roles[role.id] = role
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).off.callback(cog, ctx)

    assert sent_embed(ctx).description == 'You are not subscribed to contest reminders'
    member.remove_roles.assert_not_awaited()


# The roles the bot gives for a Codeforces rank (tle.util.bot_roles), which
# members must not give themselves: the rank update only touches members with
# a linked handle, so a rank role a member gave themselves would stay.
RANK_EXPERT = 'the bot gives it for rank Expert'


async def stored_rank_role(
    guild: MagicMock, roles: dict[int, discord.Role], user_db: UserDbConn
) -> discord.Role:
    """A role an admin chose for rank Expert, named otherwise."""
    role = make_role(guild, OTHER_ROLE_ID, 'Blue')
    roles[role.id] = role
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', role.id)
    return role


async def named_rank_role(
    guild: MagicMock, roles: dict[int, discord.Role], user_db: UserDbConn
) -> discord.Role:
    """The one role named after rank Expert, which the bot takes for it until
    an admin chooses one.
    """
    role = make_role(guild, OTHER_ROLE_ID, 'Expert')
    roles[role.id] = role
    guild.roles = list(roles.values())
    return role


RANK_ROLES = pytest.mark.parametrize(
    'make', [stored_rank_role, named_rank_role], ids=['stored', 'named']
)


@RANK_ROLES
async def test_remind_here_refuses_a_role_the_bot_gives_for_a_rank(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[..., Awaitable[discord.Role]],
) -> None:
    role = await make(guild, roles, user_db)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, role, 60)

    assert str(refused.value) == UNSUITABLE_REMINDER_ROLE_TEXT.format(
        problem=RANK_EXPERT
    )
    assert await user_db.get_reminder_settings(GUILD_ID) is None
    # Checking chose nothing: the role named after the rank isn't kept.
    stored = {} if make is named_rank_role else {'rank:expert': OTHER_ROLE_ID}
    assert await user_db.get_bot_roles(GUILD_ID) == stored
    ctx.send.assert_not_awaited()


async def test_remind_here_refuses_a_role_named_after_a_rank_if_several_are(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
) -> None:
    # With two roles named Expert, the bot gives neither for the rank, but
    # the rank update takes both from linked members.
    role = make_role(guild, OTHER_ROLE_ID, 'Expert')
    twin = make_role(guild, PINGS_ROLE_ID, 'Expert')
    roles.update({role.id: role, twin.id: twin})
    guild.roles = [role, twin]
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, role, 60)

    assert str(refused.value) == UNSUITABLE_REMINDER_ROLE_TEXT.format(
        problem='it is named after rank Expert, so the rank update takes it away'
    )
    assert await user_db.get_reminder_settings(GUILD_ID) is None


@RANK_ROLES
async def test_remind_on_refuses_a_reminder_role_that_became_a_rank_role(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[..., Awaitable[discord.Role]],
) -> None:
    # An admin made the reminder role a rank's role after choosing it.
    role = await make(guild, roles, user_db)
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    with pytest.raises(ContestCogError) as refused:
        await type(cog).on.callback(cog, ctx)

    assert str(refused.value) == UNASSIGNABLE_REMINDER_ROLE_TEXT.format(
        problem=RANK_EXPERT
    )
    member.add_roles.assert_not_awaited()


@RANK_ROLES
async def test_remind_off_still_takes_away_a_rank_role(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[..., Awaitable[discord.Role]],
) -> None:
    # Dropping it only lowers what a member shows, and undoes a self-given rank.
    role = await make(guild, roles, user_db)
    await user_db.set_reminder_settings(GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]')
    member = make_member(role)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).off.callback(cog, ctx)

    member.remove_roles.assert_awaited_once_with(role, reason=ANY)


# Ranklists


async def test_ranklist_answers_the_command_rather_than_posting_in_the_channel(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    contest = make_contest('FINISHED')
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    bot.cf_cache.ranklist_cache.get_ranklist.return_value = make_ranklist(
        contest, 'tourist'
    )
    channel = make_channel(BOT_CHANNEL_ID)
    ctx = make_ctx(guild, channel, make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    wait, contest_embed, standings = ctx.send.await_args_list
    assert wait == call(WAIT_TEXT)
    assert contest_embed.kwargs['embed'].title == CONTEST_NAME
    assert 'tourist' in standings.args[0]
    ctx.send.return_value.delete.assert_awaited_once_with()
    channel.send.assert_not_awaited()


async def test_ranklist_takes_its_wait_message_back_when_it_fails(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    contest = make_contest('BEFORE')
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    bot.cf_cache.ranklist_cache.get_ranklist.side_effect = RanklistNotMonitored(contest)
    channel = make_channel(BOT_CHANNEL_ID)
    ctx = make_ctx(guild, channel, make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    assert str(refused.value) == f"`{CONTEST_NAME}` hasn't started yet."
    ctx.send.assert_awaited_once_with(WAIT_TEXT)
    ctx.send.return_value.delete.assert_awaited_once_with()
    channel.send.assert_not_awaited()
    # Codeforces wasn't asked anything, so the server's cooldown isn't spent.
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_ranklist_of_a_contest_the_bot_does_not_know_spends_no_cooldown(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    bot.cf_cache.contest_cache.get_contest.side_effect = ContestNotFound(CONTEST_ID)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestNotFound) as refused:
        await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    assert str(refused.value) == f'Contest with ID `{CONTEST_ID}` not found'
    ctx.send.assert_not_awaited()
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_a_ranklist_shown_spends_the_server_s_cooldown(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    contest = make_contest('FINISHED')
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    bot.cf_cache.ranklist_cache.get_ranklist.return_value = make_ranklist(
        contest, 'tourist'
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    ctx.command.reset_cooldown.assert_not_called()


def make_row(
    handle: str,
    points: float,
    penalty: int = 0,
    *,
    rank: int,
    team: Sequence[str] = (),
) -> RanklistRow:
    """A contestant's row, or with ``team`` a team's of those members: problem
    A solved if it has points.
    """
    party = Party(
        contestId=CONTEST_ID,
        members=[Member(handle=member) for member in team or [handle]],
        participantType='CONTESTANT',
        teamId=1 if team else None,
        teamName=handle if team else None,
        ghost=False,
        room=None,
        startTimeSeconds=None,
    )
    result = ProblemResult(
        points=points,
        penalty=None,
        rejectedAttemptCount=0,
        type='FINAL',
        bestSubmissionTimeSeconds=600 if points else None,
    )
    return RanklistRow(
        party=party, rank=rank, points=points, penalty=penalty, problemResults=[result]
    )


def make_change(handle: str, rank: int, delta: int) -> RatingChange:
    return RatingChange(
        contestId=CONTEST_ID,
        contestName=CONTEST_NAME,
        handle=handle,
        rank=rank,
        ratingUpdateTimeSeconds=0,
        oldRating=1500,
        newRating=1500 + delta,
    )


def official_ranklist(
    contest: Contest, rows: list[RanklistRow], *changes: RatingChange
) -> Ranklist:
    """``contest``'s standings with Codeforces' official ranks and rating
    changes.
    """
    ranklist = Ranklist(contest, [watermelon(contest)], rows, 0.0, is_rated=True)
    ranklist.set_official_results(changes)
    return ranklist


def with_official_ranks() -> Ranklist:
    contest = make_contest('FINISHED')
    return official_ranklist(
        contest, [make_row('tourist', 500, rank=1)], make_change('tourist', 1, 20)
    )


def with_predictions() -> Ranklist:
    contest = make_contest('FINISHED')
    rows = [make_row('tourist', 500, rank=1)]
    ranklist = Ranklist(contest, [watermelon(contest)], rows, 0.0, is_rated=True)
    ranklist.predict({'tourist': 3000})
    return ranklist


def unrated() -> Ranklist:
    return make_ranklist(make_contest('FINISHED'), 'tourist')


def of_teams() -> Ranklist:
    """A team contest's standings: final rating changes, with listed ranks."""
    contest = make_contest('FINISHED')
    return official_ranklist(
        contest,
        [make_row('tourist', 500, rank=1, team=['alice', 'bob'])],
        make_change('alice', 1, 20),
        make_change('bob', 1, 20),
    )


@pytest.mark.parametrize(
    ('make', 'footer'),
    [
        (with_official_ranks, RANKLIST_OFFICIAL_NOTE),
        (with_predictions, RANKLIST_PREDICTED_NOTE),
        (unrated, RANKLIST_LISTED_NOTE),
        (of_teams, RANKLIST_LISTED_NOTE),
    ],
    ids=['official', 'predicted', 'unrated', 'a team contest'],
)
async def test_a_ranklist_s_footer_says_what_its_ranks_count(
    cog: Contests,
    bot: MagicMock,
    guild: MagicMock,
    make: Callable[[], Ranklist],
    footer: str,
) -> None:
    ranklist = make()
    bot.cf_cache.contest_cache.get_contest.return_value = ranklist.contest
    bot.cf_cache.ranklist_cache.get_ranklist.return_value = ranklist
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    _, contest_embed, _ = ctx.send.await_args_list
    assert contest_embed.kwargs['embed'].footer.text == footer


async def test_ranklist_of_a_contest_no_longer_monitored_asks_for_its_rating_changes(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    # Once a contest's rating changes are saved, the ranklist cache stops
    # monitoring it, so its ranklist comes with Codeforces' official ranks.
    ranklist = with_official_ranks()
    bot.cf_cache.contest_cache.get_contest.return_value = ranklist.contest
    cache = bot.cf_cache.ranklist_cache
    cache.get_ranklist.side_effect = RanklistNotMonitored(ranklist.contest)
    cache.generate_ranklist = AsyncMock(return_value=ranklist)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    cache.generate_ranklist.assert_awaited_once_with(
        CONTEST_ID, fetch_changes=True, rated_only=False
    )
    _, contest_embed, _ = ctx.send.await_args_list
    assert contest_embed.kwargs['embed'].footer.text == RANKLIST_OFFICIAL_NOTE


def data_lines(page: str) -> list[list[str]]:
    """The cells of each row of standings on ``page``, without blanks."""
    return [
        line.split()
        for line in page.splitlines()
        if line.split() and line.split()[0].isdigit()
    ]


def nobody_rated() -> Ranklist:
    """An Educational round's predicted standings, with nobody it rates: all
    of its contestants are rated 2100 or more.
    """
    contest = make_contest('FINISHED')._replace(
        type='ICPC', name='Educational Codeforces Round 183 (Rated for Div. 2)'
    )
    rows = [make_row('tourist', 1, 30, rank=1)]
    ranklist = Ranklist(contest, [watermelon(contest)], rows, 0.0, is_rated=True)
    ranklist.predict({})
    return ranklist


async def test_a_ranklist_with_nobody_rated_shows_no_rating_change(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    ranklist = nobody_rated()
    bot.cf_cache.contest_cache.get_contest.return_value = ranklist.contest
    bot.cf_cache.ranklist_cache.get_ranklist.return_value = ranklist
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist')

    *_, standings = ctx.send.await_args_list
    assert data_lines(standings.args[0]) == [['1', 'tourist:', '1', '30', '+']]


async def test_ranklist_plus_official_with_nobody_rated_finds_none_of_the_handles(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    ranklist = nobody_rated()
    ranklist.remove_unofficial_contestants()
    bot.cf_cache.contest_cache.get_contest.return_value = ranklist.contest
    cache = bot.cf_cache.ranklist_cache
    cache.get_ranklist.side_effect = RanklistNotMonitored(ranklist.contest)
    cache.generate_ranklist = AsyncMock(return_value=ranklist)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist', '+official')

    # +official asks for the standings without those the round doesn't rate.
    cache.generate_ranklist.assert_awaited_once_with(
        CONTEST_ID, fetch_changes=True, rated_only=True
    )
    assert str(refused.value) == (
        'None of these handles are in the standings of '
        '`Educational Codeforces Round 183 (Rated for Div. 2)`.'
    )


async def test_a_member_left_out_of_the_public_standings_shows_their_official_rank(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    # A Div. 1 round can leave rated contestants out too.
    contest = make_contest('FINISHED')._replace(type='ICPC')
    ranklist = official_ranklist(
        contest,
        [make_row('tourist', 1, 30, rank=1)],
        make_change('hidden', 1, 50),
        make_change('tourist', 2, 20),
    )
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    bot.cf_cache.ranklist_cache.get_ranklist.return_value = ranklist
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).ranklist.callback(cog, ctx, CONTEST_ID, 'tourist', 'HIDDEN')

    *_, standings = ctx.send.await_args_list
    page = standings.args[0]
    # No results: just the official rank and rating change, marked.
    assert data_lines(page) == [
        ['1', 'hidden:*', '+50'],
        ['2', 'tourist:', '1', '30', '+', '+20'],
    ]
    assert UNLISTED_NOTE in page.splitlines()


def test_a_member_left_out_has_a_blank_cell_for_each_column(cog: Contests) -> None:
    # table.Table needs every cell.
    contest = make_contest('FINISHED')
    ranklist = official_ranklist(
        contest, [make_row('tourist', 500, rank=2)], make_change('hidden', 1, 50)
    )
    hidden = [('hidden', ranklist.get_standing_row('hidden'))]

    *_, cf_body = cog._get_cf_or_ioi_standings_table(
        ['A', 'B'], hidden, [50], mode='cf'
    )
    *_, icpc_body = cog._get_icpc_standings_table(['A', 'B'], hidden, [50])

    assert cf_body == [[1, 'hidden:*', '', '', '', '+50']]
    assert icpc_body == [[1, 'hidden:*', '', '', '', '', '+50']]


def test_only_a_page_with_a_member_left_out_explains_the_mark(cog: Contests) -> None:
    contest = make_contest('FINISHED')
    rows = [
        make_row(f'member{rank:02}', 600 - rank, rank=rank) for rank in range(2, 19)
    ]
    ranklist = official_ranklist(
        contest,
        rows,
        make_change('hidden', 1, 50),
        *(make_change(f'member{rank:02}', rank, 10) for rank in range(2, 19)),
    )
    standings = [('hidden', ranklist.get_standing_row('hidden'))] + [
        (Ranklist.get_ranklist_lookup_key(row), row) for row in ranklist.standings
    ]

    pages = cog._make_standings_pages(contest, ['A'], standings, [50] + [10] * 17)

    first, second = (content for content, _ in pages)
    assert UNLISTED_NOTE in first.splitlines()
    assert UNLISTED_NOTE not in second


async def test_standings_go_by_rank_then_by_score(
    cog: Contests, bot: MagicMock
) -> None:
    # An Educational round's unrated row takes the rank of the rated row below
    # it, and shows above it, with its better score.
    contest = make_contest('FINISHED')._replace(
        type='ICPC', name='Educational Codeforces Round 183 (Rated for Div. 2)'
    )
    ranklist = official_ranklist(
        contest,
        [
            make_row('cherry', 6, 100, rank=1),
            make_row('strong', 5, 50, rank=2),
            make_row('bob', 5, 80, rank=3),
        ],
        make_change('cherry', 1, 90),
        make_change('hidden', 2, 70),
        make_change('bob', 3, 10),
    )
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    channel = make_channel(BOT_CHANNEL_ID)

    await cog._show_ranklist(
        channel, CONTEST_ID, ['bob', 'strong', 'hidden', 'cherry'], ranklist
    )

    page = channel.send.await_args.args[0]
    assert [cells[:2] for cells in data_lines(page)] == [
        ['1', 'cherry:'],
        ['2', 'hidden:*'],
        ['3', 'strong:'],
        ['3', 'bob:'],
    ]


# Rated virtual contests


@pytest.mark.parametrize(
    ('place', 'warning'),
    [
        (BOT_CHANNEL_ID, None),
        (STAFF_CHANNEL_ID, RATED_VC_STAFF_WARNING),
        (GENERAL_ID, RATED_VC_WARNING),
    ],
    ids=['a bot channel', 'the staff channel', 'another channel'],
)
async def test_set_ratedvc_channel_warns_where_members_cannot_use_ratedvc(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    access: AccessService,
    place: int,
    warning: str | None,
) -> None:
    channel = make_channel(place)
    ctx = make_ctx(guild, channel, make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    assert await user_db.get_rated_vc_channel(GUILD_ID) == place
    expected = RATED_VC_CHANNEL_SET_TEXT
    if warning is not None:
        # ;ratedvc works in bot channels only, and in its own channel only;
        # the staff channel counts as a bot channel, but members can't read it.
        expected = f'{expected}\n\n{warning.format(channel=channel.mention)}'
    assert sent_embed(ctx).description == expected


@pytest.mark.parametrize(
    'parent',
    [BOT_CHANNEL_ID, STAFF_CHANNEL_ID, GENERAL_ID],
    ids=['in a bot channel', 'in the staff channel', 'elsewhere'],
)
async def test_set_ratedvc_channel_refuses_a_thread(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    access: AccessService,
    parent: int,
) -> None:
    # A thread closes after a while, and discord.py then forgets it: the bot
    # would say there is no rated virtual contest channel, and post nowhere.
    ctx = make_ctx(guild, make_thread(parent), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).set_ratedvc_channel.callback(cog, ctx)

    assert str(refused.value) == NOT_IN_A_THREAD_MESSAGE
    assert NOT_IN_A_THREAD_MESSAGE == (
        'Use this command in a channel, not a thread: a thread closes after a '
        "while, and the bot then can't find it."
    )
    assert await user_db.get_rated_vc_channel(GUILD_ID) is None
    ctx.send.assert_not_awaited()


async def test_without_bot_channels_set_ratedvc_channel_warns(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    bot.access = AccessService(bot)  # a server whose access settings are unset
    channel = make_channel(GENERAL_ID)
    ctx = make_ctx(guild, channel, make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    warning = RATED_VC_WARNING.format(channel=channel.mention)
    assert sent_embed(ctx).description == f'{RATED_VC_CHANNEL_SET_TEXT}\n\n{warning}'


async def test_without_an_access_service_set_ratedvc_channel_never_warns(
    cog: Contests, user_db: UserDbConn, guild: MagicMock
) -> None:
    ctx = make_ctx(guild, make_channel(GENERAL_ID), make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    assert await user_db.get_rated_vc_channel(GUILD_ID) == GENERAL_ID
    assert sent_embed(ctx).description == RATED_VC_CHANNEL_SET_TEXT


@pytest.mark.parametrize(
    ('rated_vc_channel', 'text'),
    [
        (
            None,
            'There is no rated virtual contest channel yet. Ask an admin to set one.',
        ),
        (
            BOT_CHANNEL_ID,
            f'Use this command in <#{BOT_CHANNEL_ID}>, the rated virtual contest '
            'channel.',
        ),
    ],
    ids=['none set', 'another channel'],
)
async def test_ratedvc_says_where_it_works(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    rated_vc_channel: int | None,
    text: str,
) -> None:
    if rated_vc_channel is not None:
        await user_db.set_rated_vc_channel(GUILD_ID, rated_vc_channel)
    ctx = make_ctx(guild, make_channel(STAFF_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    assert str(refused.value) == text
    # Codeforces wasn't asked anything, so the member's cooldown isn't spent.
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_ratedvc_refused_after_asking_codeforces_spends_its_cooldown(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest('FINISHED')
    # Too few contestants were rated.
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=[]))
    await user_db.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError, match="can't be a rated virtual contest"):
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    ctx.command.reset_cooldown.assert_not_called()
    assert cog._signups == {}


async def test_ratedvc_refuses_a_contest_it_cannot_score_before_asking_codeforces(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest(
        'FINISHED'
    )._replace(type='IOI')
    rating_changes = AsyncMock(return_value=[])
    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)
    await user_db.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    assert str(refused.value) == UNSCORABLE_RATED_VC_TEXT.format(
        name=f'`{CONTEST_NAME}`'
    )
    rating_changes.assert_not_awaited()
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


def findable_member(guild: MagicMock, member_id: int, name: str) -> MagicMock:
    """A member of the server, whom ``guild.get_member`` finds."""
    member = make_member()
    member.id = member_id
    member.mention = f'<@{member_id}>'
    member.display_name = name.capitalize()
    member.guild_permissions = discord.Permissions.none()
    found = getattr(guild, 'members_found', {})
    found[member_id] = member
    guild.members_found = found
    guild.get_member.side_effect = found.get
    return member


def people(guild: MagicMock) -> tuple[MagicMock, MagicMock, MagicMock]:
    """Alice, Bob and Carol, members of the server."""
    return (
        findable_member(guild, MEMBER_ID, 'alice'),
        findable_member(guild, OTHER_ID, 'bob'),
        findable_member(guild, THIRD_ID, 'carol'),
    )


async def ready_for_ratedvc(
    bot: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    handles: Mapping[int, str],
) -> AsyncMock:
    """A rated contest that none of the members with ``handles`` has seen,
    and the rated virtual contest channel. Returns Codeforces' answer of the
    contests that handles have submitted to.
    """
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest('FINISHED')
    changes = [make_change(f'rated{rank}', rank, 0) for rank in range(1, 51)]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=changes))
    monkeypatch.setattr(cf_common, 'user_db', user_db)
    visited = AsyncMock(return_value=set())
    monkeypatch.setattr(cf_common, 'get_visited_contests', visited)
    for member_id, handle in handles.items():
        await user_db.set_handle(member_id, GUILD_ID, handle)
    await user_db.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    return visited


@pytest.fixture
async def visited(
    bot: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> AsyncMock:
    """Ready for ;ratedvc, with Alice, Bob and Carol's handles linked."""
    return await ready_for_ratedvc(
        bot,
        user_db,
        monkeypatch,
        {MEMBER_ID: 'alice', OTHER_ID: 'bob', THIRD_ID: 'carol'},
    )


async def open_signup(
    cog: Contests, guild: MagicMock, author: MagicMock | None = None
) -> tuple[_SignUp, MagicMock]:
    """Post a sign-up with ;ratedvc; the sign-up, and the context."""
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), author or make_member())
    await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)
    return cog._signups[guild.id], ctx


def make_press(bot: MagicMock, member: MagicMock) -> MagicMock:
    """A press of a button by ``member``; its answers are recorded."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = member
    interaction.guild_id = GUILD_ID
    interaction.client = bot
    interaction.is_expired.return_value = False
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


def answer(interaction: MagicMock) -> str:
    """The one answer to a press, which only the member who pressed sees."""
    [sent] = (
        interaction.followup.send.await_args_list
        + interaction.response.send_message.await_args_list
    )
    assert sent.kwargs['ephemeral'] is True
    return str(sent.kwargs['embed'].description)


async def join(cog: Contests, signup: _SignUp, member: MagicMock) -> str:
    """Press Join as ``member``; the answer."""
    assert signup.view is not None
    interaction = make_press(cog.bot, member)
    await signup.view.join_button.callback(interaction)
    return answer(interaction)


async def leave(cog: Contests, signup: _SignUp, member: MagicMock) -> str:
    """Press the sign-up's Leave as ``member``; the answer."""
    assert signup.view is not None
    interaction = make_press(cog.bot, member)
    await signup.view.leave_button.callback(interaction)
    return answer(interaction)


def shown(signup: _SignUp) -> discord.Embed:
    """The sign-up as it was last shown."""
    assert signup.message is not None
    embed = signup.message.edit.await_args.kwargs['embed']
    assert isinstance(embed, discord.Embed)
    return embed


def joined_field(embed: discord.Embed) -> tuple[str, str]:
    [field] = embed.fields
    return str(field.name), str(field.value)


async def test_ratedvc_refuses_names_before_asking_codeforces(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
) -> None:
    # Nobody takes part without pressing Join.
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID, members=f'<@{OTHER_ID}>')

    assert str(refused.value) == RATED_VC_NAMES_TEXT
    cf.contest.ratingChanges.assert_not_awaited()
    ctx.command.reset_cooldown.assert_called_once_with(ctx)
    assert cog._signups == {}
    assert await user_db.get_ongoing_rated_vc_ids() == []


async def test_ratedvc_posts_a_sign_up_with_nobody_in_it(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
    clock: 'Clock',
) -> None:
    signup, ctx = await open_signup(cog, guild)

    embed = sent_embed(ctx)
    assert embed.title == f'Rated virtual contest: {CONTEST_NAME}'
    assert f'It starts <t:{VC_START + 5 * 60}:R>' in str(embed.description)
    assert 'You will have 130 minutes to finish it.' in str(embed.description)
    assert joined_field(embed) == ('Joined (0/25)', 'Nobody yet.')
    view = ctx.send.await_args.kwargs['view']
    assert view is signup.view
    assert [item.label for item in view.children] == ['Join', 'Leave']
    assert signup.message is ctx.send.return_value
    assert signup.joined == {}
    assert await user_db.get_ongoing_rated_vc_ids() == []
    visited.assert_not_awaited()
    ctx.command.reset_cooldown.assert_not_called()


async def test_a_server_has_one_sign_up_open_at_a_time(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
) -> None:
    signup, _ = await open_signup(cog, guild)
    assert signup.message is not None
    signup.message.jump_url = 'https://discord.com/channels/1/2/3'
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    assert str(refused.value) == RATED_VC_SIGNUP_OPEN_TEXT.format(
        link='https://discord.com/channels/1/2/3'
    )
    ctx.command.reset_cooldown.assert_called_once_with(ctx)
    # Another server may open one meanwhile.
    other_guild = MagicMock(spec=discord.Guild, id=GUILD_ID + 1)
    await user_db.set_rated_vc_channel(GUILD_ID + 1, BOT_CHANNEL_ID)
    other, _ = await open_signup(cog, other_guild)
    assert cog._signups == {GUILD_ID: signup, GUILD_ID + 1: other}


async def test_a_sign_up_opened_while_codeforces_was_asked_is_the_only_one(
    cog: Contests,
    guild: MagicMock,
    visited: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both_asked = asyncio.Event()
    calls = 0

    async def rating_changes(contest_id: int) -> list[RatingChange]:
        nonlocal calls
        calls += 1
        if calls == 2:
            both_asked.set()
        await both_asked.wait()
        return [make_change(f'rated{rank}', rank, 0) for rank in range(1, 51)]

    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)
    contexts = [
        make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member()) for _ in range(2)
    ]

    results = await asyncio.gather(
        *(type(cog).ratedvc.callback(cog, ctx, CONTEST_ID) for ctx in contexts),
        return_exceptions=True,
    )

    assert [type(result) for result in results].count(ContestCogError) == 1
    assert sum(ctx.send.await_count for ctx in contexts) == 1


async def test_join_adds_the_member_with_one_codeforces_request(
    cog: Contests,
    guild: MagicMock,
    visited: AsyncMock,
    clock: 'Clock',
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    interaction = make_press(cog.bot, alice)
    assert signup.view is not None

    await signup.view.join_button.callback(interaction)

    # Codeforces is asked, so the answer waits, privately.
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert answer(interaction) == (
        f'You joined `{CONTEST_NAME}`. It starts <t:{VC_START + 5 * 60}:R>.'
    )
    visited.assert_awaited_once_with(['alice'])
    assert signup.joined == {MEMBER_ID: 'alice'}
    assert signup.checking == set()
    assert joined_field(shown(signup)) == ('Joined (1/25)', f'<@{MEMBER_ID}>')


async def test_join_twice_is_refused_without_asking_codeforces_again(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)

    assert await join(cog, signup, alice) == RATED_VC_JOINED_TEXT
    visited.assert_awaited_once()


async def test_a_full_sign_up_refuses_a_join_stating_the_limit(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    signup.joined.update({member_id: f'h{member_id}' for member_id in range(24)})

    # The 25th joins; the 26th is refused, before Codeforces is asked.
    assert (await join(cog, signup, alice)).startswith('You joined')
    visited.reset_mock()
    refusal = await join(cog, signup, bob)

    assert refusal == RATED_VC_FULL_TEXT.format(limit=25)
    assert 'at most 25 members' in refusal
    visited.assert_not_awaited()
    assert len(signup.joined) == 25
    assert OTHER_ID not in signup.joined


async def test_two_joins_for_the_last_place_admit_one(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    signup.joined.update({member_id: f'h{member_id}' for member_id in range(24)})

    answers = await asyncio.gather(join(cog, signup, alice), join(cog, signup, bob))

    assert sorted(text.startswith('You joined') for text in answers) == [False, True]
    assert RATED_VC_FULL_TEXT.format(limit=25) in answers
    assert len(signup.joined) == 25


async def test_join_without_a_handle_is_refused(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    dave = findable_member(guild, THIRD_ID + 1, 'dave')
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, dave) == RATED_VC_NO_HANDLE_TEXT
    visited.assert_not_awaited()
    assert signup.joined == {}
    assert signup.checking == set()  # the place is free again


async def test_join_by_a_member_in_a_rated_virtual_contest_is_refused(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    # In another server's contest: a member is in one at most, anywhere.
    await user_db.create_rated_vc(CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID])
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, alice) == RATED_VC_BUSY_TEXT
    visited.assert_not_awaited()
    assert signup.joined == {}


async def test_join_by_a_member_who_submitted_is_refused_and_remembered(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    visited.return_value = {CONTEST_ID}
    signup, _ = await open_signup(cog, guild)
    refusal = RATED_VC_VISITED_TEXT.format(name=f'`{CONTEST_NAME}`')

    assert await join(cog, signup, alice) == refusal
    assert await join(cog, signup, alice) == refusal
    visited.assert_awaited_once_with(['alice'])
    assert signup.joined == {}


async def test_join_when_codeforces_fails_asks_to_try_again(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    visited.side_effect = cf.ClientError()
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, alice) == RATED_VC_CODEFORCES_TEXT
    assert signup.joined == {}
    assert signup.checking == set()

    visited.side_effect = None
    assert (await join(cog, signup, alice)).startswith('You joined')


async def test_join_in_a_second_server_is_refused(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    other_guild = MagicMock(spec=discord.Guild, id=GUILD_ID + 1)
    await user_db.set_rated_vc_channel(GUILD_ID + 1, BOT_CHANNEL_ID)
    await user_db.set_handle(MEMBER_ID, GUILD_ID + 1, 'alice')
    elsewhere, _ = await open_signup(cog, other_guild)
    await join(cog, elsewhere, alice)
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, alice) == RATED_VC_OTHER_SIGNUP_TEXT
    assert signup.joined == {}
    assert elsewhere.joined == {MEMBER_ID: 'alice'}


async def test_join_after_the_start_is_refused(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await cog._start_rated_vc(signup)

    assert await join(cog, signup, bob) == RATED_VC_CLOSED_TEXT
    assert signup.joined == {MEMBER_ID: 'alice'}


async def test_a_join_checked_while_the_sign_up_closes_is_refused(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    asked, answered = asyncio.Event(), asyncio.Event()

    async def slow(handles: list[str]) -> set[int]:
        asked.set()
        await answered.wait()
        return set()

    visited.side_effect = slow
    joining = asyncio.create_task(join(cog, signup, alice))
    await asked.wait()
    # Still being checked: leaving waits, and the place is held.
    assert await leave(cog, signup, alice) == RATED_VC_CHECKING_TEXT
    await cog._start_rated_vc(signup)
    answered.set()

    assert await joining == RATED_VC_CLOSED_TEXT
    assert signup.joined == {}
    assert await user_db.get_ongoing_rated_vc_ids() == []


async def test_join_switched_off_is_refused_privately_before_anything(
    cog: Contests,
    guild: MagicMock,
    visited: AsyncMock,
    access: AccessService,
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await access.change(
        GUILD_ID, lambda settings: settings.with_limit('ratedvc', Limit(off=True))
    )
    interaction = make_press(cog.bot, alice)
    assert signup.view is not None

    await signup.view.join_button.callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(
        embed=ANY, ephemeral=True
    )
    interaction.response.defer.assert_not_awaited()
    visited.assert_not_awaited()
    assert signup.joined == {}


async def test_leave_switched_off_is_refused_privately(
    cog: Contests,
    guild: MagicMock,
    visited: AsyncMock,
    access: AccessService,
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await access.change(
        GUILD_ID,
        lambda settings: settings.with_limit('ratedvc leave', Limit(off=True)),
    )
    interaction = make_press(cog.bot, alice)
    assert signup.view is not None

    await signup.view.leave_button.callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(
        embed=ANY, ephemeral=True
    )
    assert answer(interaction) != RATED_VC_LEFT_SIGNUP_TEXT
    assert signup.joined == {MEMBER_ID: 'alice'}


async def test_leave_takes_the_member_out_of_the_sign_up(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)

    assert await leave(cog, signup, bob) == RATED_VC_NOT_JOINED_TEXT
    assert await leave(cog, signup, alice) == RATED_VC_LEFT_SIGNUP_TEXT
    assert signup.joined == {}
    assert joined_field(shown(signup)) == ('Joined (0/25)', 'Nobody yet.')


async def test_the_contest_starts_for_exactly_those_who_joined(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
    clock: 'Clock',
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await join(cog, signup, bob)

    await cog._start_rated_vc(signup)

    [vc_id] = await user_db.get_ongoing_rated_vc_ids()
    assert await user_db.get_rated_vc_user_ids(vc_id) == [
        str(MEMBER_ID),
        str(OTHER_ID),
    ]
    vc = await user_db.get_rated_vc(vc_id)
    # The contest's 2 hours, and the 10 minutes to start it.
    assert (vc.start_time, vc.finish_time) == (clock.now, clock.now + 130 * 60)
    starting, alert = signup.channel.send.await_args_list
    assert starting.kwargs['embed'].title == f'Starting {CONTEST_NAME} for:'
    assert starting.kwargs['embed'].description == (
        f'[alice]({cf.PROFILE_BASE_URL}alice)\n[bob]({cf.PROFILE_BASE_URL}bob)'
    )
    assert alert.kwargs['embed'].description == (
        'You have 130 minutes to finish the contest!\n'
        + RATED_VC_START_TEXT.format(minutes=10)
    )
    # Only those who joined are pinged.
    assert alert.args == (f'<@{MEMBER_ID}> <@{OTHER_ID}>',)
    mentions = alert.kwargs['allowed_mentions']
    assert (mentions.everyone, mentions.roles) == (False, False)
    assert [user.id for user in mentions.users] == [MEMBER_ID, OTHER_ID]
    view = alert.kwargs['view']
    assert isinstance(view, RatedVcLeaveView)
    assert (view.vc_id, view.finish_time, view.timeout) == (
        vc_id,
        vc.finish_time,
        130 * 60,
    )
    assert view.message is signup.channel.send.return_value
    assert cog.leave_views == {view}
    # The sign-up has closed, and its buttons are disabled.
    assert signup.view is not None
    assert all(item.disabled for item in signup.view.children)
    assert signup.message is not None
    signup.message.edit.assert_awaited_with(embed=ANY, view=signup.view)
    assert str(shown(signup).description).startswith('The sign-up has closed.')
    assert cog._signups == {}


async def test_the_sign_up_shows_it_closed_once_the_contest_is_stored(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    assert signup.message is not None
    stored_by_then: list[list[int]] = []

    async def edit(**kwargs: Any) -> None:
        stored_by_then.append(await user_db.get_ongoing_rated_vc_ids())

    signup.message.edit.side_effect = edit

    await cog._start_rated_vc(signup)

    # ;ratedvc leave finds the contest whenever the sign-up looks closed.
    [[vc_id]] = stored_by_then
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]


async def test_a_closed_sign_up_is_never_shown_open_again(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    assert signup.message is not None
    # The edit showing Alice is slow, and the contest starts meanwhile.
    refreshing, released = asyncio.Event(), asyncio.Event()
    landed_open: list[bool] = []

    async def edit(**kwargs: Any) -> None:
        shows_open = 'Press **Join**' in str(kwargs['embed'].description)
        if not refreshing.is_set():
            refreshing.set()
            await released.wait()
        landed_open.append(shows_open)

    signup.message.edit.side_effect = edit
    refresh = asyncio.create_task(cog.refresh_signup(signup))
    await refreshing.wait()
    start = asyncio.create_task(cog._start_rated_vc(signup))
    while not await user_db.get_ongoing_rated_vc_ids():
        await asyncio.sleep(0.01)
    for _ in range(20):  # the start goes on to show the sign-up closed
        await asyncio.sleep(0)
    released.set()
    await asyncio.gather(refresh, start)
    await cog.refresh_signup(signup)  # after the close: nothing

    # The closed sign-up is what was shown last.
    assert landed_open == [True, False]


async def test_a_sign_up_nobody_joined_starts_nothing(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    signup, _ = await open_signup(cog, guild)

    await cog._start_rated_vc(signup)

    signup.channel.send.assert_awaited_once()
    assert signup.channel.send.await_args.kwargs['embed'].description == (
        RATED_VC_NOBODY_TEXT.format(name=f'`{CONTEST_NAME}`')
    )
    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert cog._signups == {}


async def test_a_member_in_a_contest_by_the_start_is_left_out_and_named(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await join(cog, signup, bob)
    elsewhere = await user_db.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [OTHER_ID]
    )

    await cog._start_rated_vc(signup)

    ongoing = await user_db.get_ongoing_rated_vc_ids()
    [vc_id] = [vc_id for vc_id in ongoing if vc_id != elsewhere]
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]
    starting, alert = signup.channel.send.await_args_list
    assert starting.kwargs['embed'].description == (
        f'[alice]({cf.PROFILE_BASE_URL}alice)\n\nLeft out, as they are in another '
        f'rated virtual contest: <@{OTHER_ID}>'
    )
    assert alert.args == (f'<@{MEMBER_ID}>',)


async def test_a_sign_up_whose_members_are_all_busy_starts_nothing(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    elsewhere = await user_db.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID]
    )

    await cog._start_rated_vc(signup)

    assert await user_db.get_ongoing_rated_vc_ids() == [elsewhere]
    signup.channel.send.assert_awaited_once()
    assert signup.channel.send.await_args.kwargs['embed'].description == (
        RATED_VC_ALL_BUSY_TEXT.format(name=f'`{CONTEST_NAME}`')
    )


async def test_the_contest_starts_once_the_sign_up_time_has_passed(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(contests, '_RATED_VC_SIGNUP_TIME', 0)
    signup, _ = await open_signup(cog, guild)
    # Its task hasn't run yet: Alice joins before the time has passed.
    signup.joined[MEMBER_ID] = 'alice'
    assert signup.task is not None

    await asyncio.wait_for(signup.task, 5)

    [vc_id] = await user_db.get_ongoing_rated_vc_ids()
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]
    assert cog._signups == {}


async def test_unloading_the_cog_drops_its_sign_ups(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    assert signup.task is not None

    await cog.cog_unload()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(signup.task, 5)
    assert cog._signups == {}
    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert signup.view is not None
    assert signup.view.is_finished()


async def press_leave(cog: Contests, vc_id: int, member: MagicMock) -> str:
    """Press the Leave under the start of the contest ``vc_id``; the answer."""
    view = RatedVcLeaveView(cog, vc_id, finish_time=VC_FINISH)
    interaction = make_press(cog.bot, member)
    await view.leave_button.callback(interaction)
    return answer(interaction)


async def test_leave_under_the_start_takes_the_member_out_of_that_contest(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, carol = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    other = await user_db.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID, [THIRD_ID]
    )

    assert await press_leave(cog, other, alice) == RATED_VC_NOT_IN_TEXT
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(OTHER_ID)]
    assert await user_db.get_rated_vc_user_ids(other) == [str(THIRD_ID)]
    assert sorted(await user_db.get_ongoing_rated_vc_ids()) == sorted([vc_id, other])
    assert await press_leave(cog, vc_id, carol) == RATED_VC_NOT_IN_TEXT


async def test_the_leave_under_the_start_switched_off_is_refused_privately(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    access: AccessService,
    clock: 'Clock',
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    await access.change(
        GUILD_ID,
        lambda settings: settings.with_limit('ratedvc leave', Limit(off=True)),
    )

    assert await press_leave(cog, vc_id, alice) != RATED_VC_LEFT_TEXT

    assert str(MEMBER_ID) in await user_db.get_rated_vc_user_ids(vc_id)


async def test_the_last_member_to_leave_ends_the_contest(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})

    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert await user_db.get_ongoing_rated_vc_ids() == []


@pytest.mark.parametrize('how', ['time is up', 'finished'])
async def test_leave_after_the_end_says_the_contest_has_ended(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, clock: 'Clock', how: str
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    if how == 'time is up':
        clock.now = VC_FINISH
    else:
        await user_db.finish_rated_vc(vc_id)

    assert await press_leave(cog, vc_id, alice) == RATED_VC_ENDED_TEXT
    assert str(MEMBER_ID) in await user_db.get_rated_vc_user_ids(vc_id)


async def test_a_press_does_not_put_off_the_end_of_the_leave_under_the_start(
    cog: Contests, guild: MagicMock, clock: 'Clock'
) -> None:
    view = RatedVcLeaveView(cog, 1, finish_time=VC_FINISH)
    assert view.timeout == 130 * 60
    clock.now = VC_START + 100 * 60

    # discord.py restarts the timeout from this after the check.
    assert await view.interaction_check(make_press(cog.bot, make_member())) is True

    assert view.timeout == 30 * 60


async def test_the_leave_under_the_start_is_disabled_when_the_contest_ends(
    cog: Contests,
) -> None:
    view = RatedVcLeaveView(cog, 1, finish_time=0.0)
    view.message = MagicMock(spec=discord.Message)
    cog.leave_views.add(view)

    await view.on_timeout()

    assert all(item.disabled for item in view.children)
    view.message.edit.assert_awaited_once_with(view=view)
    assert cog.leave_views == set()


async def test_ratedvc_leave_takes_the_member_out_of_the_sign_up(
    cog: Contests, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).ratedvc_leave.callback(cog, ctx)

    assert sent_embed(ctx).description == RATED_VC_LEFT_SIGNUP_TEXT
    assert signup.joined == {}
    assert joined_field(shown(signup)) == ('Joined (0/25)', 'Nobody yet.')


async def test_ratedvc_leave_takes_the_member_out_of_this_server_s_contest(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).ratedvc_leave.callback(cog, ctx)

    assert sent_embed(ctx).description == RATED_VC_LEFT_TEXT
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(OTHER_ID)]


async def test_ratedvc_leave_with_nothing_to_leave_says_so(
    cog: Contests, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    # Another server's contest is its own.
    elsewhere = await user_db.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID + 1, [MEMBER_ID]
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc_leave.callback(cog, ctx)

    assert str(refused.value) == RATED_VC_NOTHING_TO_LEAVE_TEXT
    assert await user_db.get_rated_vc_user_ids(elsewhere) == [str(MEMBER_ID)]


def test_ratedvc_help_states_the_limit_and_the_times(cog: Contests) -> None:
    help_text = ' '.join(str(type(cog).ratedvc.help).split())

    assert 'at most 25,' in help_text
    assert 'After 5 minutes it starts' in help_text
    assert 'plus 10 minutes to start it' in help_text


async def test_unregistervc_takes_a_member_out_of_their_ongoing_contest_only(
    cog: Contests, user_db: UserDbConn, guild: MagicMock
) -> None:
    alice = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)
    old = await user_db.create_rated_vc(CONTEST_ID, 0.0, 1.0, GUILD_ID, [MEMBER_ID])
    await user_db.record_rated_vc_results(old, {str(MEMBER_ID): 100})

    with pytest.raises(ContestCogError) as refused:
        await type(cog)._unregistervc.callback(cog, ctx, alice)
    assert str(refused.value) == (
        f"<@{MEMBER_ID}> isn't in a rated virtual contest of this server."
    )

    new = await user_db.create_rated_vc(CONTEST_ID, 2.0, 3.0, GUILD_ID, [MEMBER_ID])
    await type(cog)._unregistervc.callback(cog, ctx, alice)

    assert await user_db.get_rated_vc_user_ids(new) == []
    # The finished contest's rating stays.
    assert await vc_rating(user_db, MEMBER_ID) == 1600


async def test_unregistervc_leaves_another_servers_contest_alone(
    cog: Contests, user_db: UserDbConn, guild: MagicMock
) -> None:
    alice = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)
    elsewhere = await user_db.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID]
    )

    with pytest.raises(ContestCogError) as refused:
        await type(cog)._unregistervc.callback(cog, ctx, alice)

    assert str(refused.value) == (
        f"<@{MEMBER_ID}> isn't in a rated virtual contest of this server."
    )
    assert await user_db.get_rated_vc_user_ids(elsewhere) == [str(MEMBER_ID)]


@pytest.fixture
async def rated(user_db: UserDbConn) -> None:
    """Alice, whose handle is tourist, finished a rated virtual contest with
    a rating of 1600.
    """
    await user_db.set_handle(MEMBER_ID, GUILD_ID, 'tourist')
    vc_id = await user_db.create_rated_vc(CONTEST_ID, 0.0, 1.0, GUILD_ID, [MEMBER_ID])
    await user_db.update_vc_rating(vc_id, MEMBER_ID, 1600)


class Typing:
    """Stands in for ``ctx.typing()``, noting when it starts and ends."""

    def __init__(self, steps: list[str]) -> None:
        self.steps = steps

    async def __aenter__(self) -> None:
        self.steps.append('typing')

    async def __aexit__(self, *exc_info: Any) -> None:
        self.steps.append('typed')


@pytest.mark.usefixtures('rated')
async def test_vcratings_defers_its_answer_before_finding_the_members(
    cog: Contests, guild: MagicMock
) -> None:
    # On slash, typing defers the answer, which must come within 3 seconds.
    steps: list[str] = []
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)
    ctx.typing.return_value = Typing(steps)
    ctx.send.side_effect = lambda *args, **kwargs: steps.append('answered')

    async def find(ctx: Any, argument: str) -> MagicMock:
        steps.append('found a member')
        return member

    cog.member_converter = MagicMock(convert=AsyncMock(side_effect=find))

    await type(cog).vcratings.callback(cog, ctx)

    assert steps == ['typing', 'found a member', 'typed', 'answered']


@pytest.mark.usefixtures('rated')
async def test_vcratings_leaves_out_a_member_who_left(
    cog: Contests,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bob left while the bot was down: his handle is still marked active.
    vc_id = await user_db.create_rated_vc(CONTEST_ID, 2.0, 3.0, GUILD_ID, [OTHER_ID])
    await user_db.set_handle(OTHER_ID, GUILD_ID, 'petr')
    await user_db.record_rated_vc_results(vc_id, {str(OTHER_ID): 40})
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    async def find(ctx: Any, argument: str) -> MagicMock:
        if int(argument) == OTHER_ID:
            raise commands.MemberNotFound(argument)
        return make_member()

    cog.member_converter = MagicMock(convert=AsyncMock(side_effect=find))
    pages: list[Any] = []

    async def paginate(channel: Any, given: list[Any], **kwargs: Any) -> None:
        pages.extend(given)

    monkeypatch.setattr(contests.paginator, 'paginate', paginate)

    await type(cog).vcratings.callback(cog, ctx)

    # Alice alone, rather than a failure.
    [(_, embed)] = pages
    assert 'tourist' in embed.description
    assert 'petr' not in embed.description


@pytest.mark.usefixtures('rated')
async def test_vcratings_lists_the_rated_members_in_one_query(
    cog: Contests, guild: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.set_handle(OTHER_ID, GUILD_ID, 'petr')  # linked, never rated
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())
    found: list[int] = []

    async def find(ctx: Any, argument: str) -> MagicMock:
        found.append(int(argument))
        return make_member()

    cog.member_converter = MagicMock(convert=AsyncMock(side_effect=find))

    async def show() -> None:
        found.clear()
        await type(cog).vcratings.callback(cog, ctx)

    assert await fails_cleanly_at_every_statement(user_db.database, show) == 1
    # Only the rated member is looked up.
    assert found == [MEMBER_ID]


@pytest.mark.usefixtures('rated')
async def test_vcrating_plots_each_member_once_whatever_they_are_called(
    cog: Contests,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for finish, rating in ((2.0, 1300), (3.0, 1350)):
        vc_id = await user_db.create_rated_vc(
            CONTEST_ID, 0.0, finish, GUILD_ID, [OTHER_ID]
        )
        await user_db.update_vc_rating(vc_id, OTHER_ID, rating)
        await user_db.finish_rated_vc(vc_id)
    alice, namesake = make_member(), make_member()
    namesake.id = OTHER_ID
    drawn = rating_plots(monkeypatch)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).vcrating.callback(cog, ctx, namesake, alice, namesake)

    lines, legend, in_plot_thread = drawn[-1]
    assert lines == [(1300, 1350), (1600,)]
    # Each with the rating they have now.
    assert legend == ['Alice (1350)', 'Alice (1600)']
    assert in_plot_thread
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.kwargs['file'].filename == 'plot.png'

    await type(cog).vcrating.callback(cog, ctx)

    assert drawn[-1] == ([(1600,)], ['Alice (1600)'], True)


def rating_plots(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[list[tuple[float, ...]], list[str], bool]]:
    """The ratings each rating plot drew a line through, a member's after
    another, its legend, and whether it was drawn in the one plot thread, as
    each plot is, one at a time, recorded as the plot is drawn. Rating lines
    are the ones with a marker at each rating; the others are the
    background's.
    """
    drawn: list[tuple[list[tuple[float, ...]], list[str], bool]] = []
    render = gc.render

    def rendered(
        draw: gc.Draw, figsize: tuple[float, float] | None = None
    ) -> discord.File:
        def recorded(fig: Figure, ax: Axes) -> None:
            draw(fig, ax)
            legend = ax.get_legend()
            drawn.append(
                (
                    [
                        tuple(float(y) for y in line.get_ydata())
                        for line in ax.lines
                        if line.get_marker() == 'o'
                    ],
                    [text.get_text() for text in legend.get_texts()],
                    threading.current_thread().name.startswith('plot'),
                )
            )

        return render(recorded, figsize)

    monkeypatch.setattr(gc, 'render', rendered)
    return drawn


async def test_vcrating_counts_a_member_named_twice_once(
    cog: Contests, guild: MagicMock
) -> None:
    members = []
    for number in range(6):
        member = make_member()
        member.id = MEMBER_ID + number
        members.append(member)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), members[0])

    with pytest.raises(ContestCogError, match='^Name at most 5 members.$'):
        await type(cog).vcrating.callback(cog, ctx, *members)
    # Five members, so the first one's missing ratings are noticed instead.
    with pytest.raises(ContestCogError, match="hasn't finished a rated"):
        await type(cog).vcrating.callback(cog, ctx, *members[:5], members[0])


# The rated virtual contest watcher

# A rated virtual contest of the 2-hour contest, which ends 10 minutes later,
# as its members have 10 minutes to start it.
VC_START = 1_700_000_000
VC_FINISH = VC_START + 7200 + 10 * 60
SUBMISSION_IDS = itertools.count(1)


class Clock:
    """The time, which the tests move on."""

    def __init__(self) -> None:
        self.now: float = VC_START

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """The cog's clock."""
    clock = Clock()
    monkeypatch.setattr(contests, 'time', SimpleNamespace(time=clock))
    return clock


def virtual_submission(
    handle: str,
    minutes: float,
    verdict: str | None = 'OK',
    *,
    started: int = VC_START + 60,
) -> Submission:
    """``handle``'s virtual submission for problem A, ``minutes`` after they
    started the contest on Codeforces, at ``started``.
    """
    created = started + round(60 * minutes)
    return Submission(
        id=next(SUBMISSION_IDS),
        contestId=CONTEST_ID,
        problem=watermelon(make_contest('FINISHED')),
        author=Party(
            contestId=CONTEST_ID,
            members=[Member(handle=handle)],
            participantType='VIRTUAL',
            teamId=None,
            teamName=None,
            ghost=False,
            room=None,
            startTimeSeconds=started,
        ),
        programmingLanguage='C++',
        verdict=verdict,
        creationTimeSeconds=created,
        relativeTimeSeconds=created - started,
        passedTestCount=3,
    )


class Submissions:
    """Codeforces' answers to contest.status: each handle's submissions to the
    contest, newest first. Each request is recorded.
    """

    def __init__(self) -> None:
        self.by_handle: dict[str, list[Submission]] = {}
        self.errors: dict[str, Exception] = {}
        self.requests: list[str] = []
        # Runs as each request is answered: time passes meanwhile.
        self.answering: Callable[[], None] = lambda: None

    async def status(
        self, *, contest_id: int, handle: str | None = None
    ) -> list[Submission]:
        assert contest_id == CONTEST_ID
        assert handle is not None
        self.requests.append(handle)
        self.answering()
        if handle in self.errors:
            raise self.errors[handle]
        return sorted(
            self.by_handle.get(handle, []),
            key=lambda submission: -submission.creationTimeSeconds,
        )


@pytest.fixture
def submissions(monkeypatch: pytest.MonkeyPatch) -> Submissions:
    fake = Submissions()
    monkeypatch.setattr(cf.contest, 'status', fake.status)
    return fake


class VcStandings:
    """The ranklist cache's standings of a rated virtual contest: a point for
    each accepted submission, and the rating change that the test sets for
    each handle. Records the participations it scores.
    """

    def __init__(self) -> None:
        self.deltas: dict[str, int] = {}
        self.scored: list[dict[str, virtual.VirtualParticipation]] = []

    async def generate_vc_ranklist(
        self,
        contest_id: int,
        handle_to_member_id: Mapping[str, Any],
        participations: Mapping[str, virtual.VirtualParticipation],
    ) -> Ranklist:
        assert contest_id == CONTEST_ID
        self.scored.append(dict(participations))
        contest = make_contest('FINISHED')
        rows = [
            RanklistRow(
                party=participation.party,
                rank=1,
                points=float(
                    sum(
                        submission.verdict == 'OK'
                        for submission in participation.submissions
                    )
                ),
                penalty=0,
                problemResults=[],
            )
            for participation in participations.values()
        ]
        ranklist = Ranklist(contest, [watermelon(contest)], rows, 0.0, is_rated=True)
        # As the cache keys them: by the handle as Codeforces spells it.
        ranklist.delta_by_handle = {
            Ranklist.get_ranklist_lookup_key(row): self.deltas.get(handle, 0)
            for handle, row in zip(participations, rows, strict=True)
        }
        ranklist.deltas_status = 'Predicted'
        return ranklist


@pytest.fixture
def vc_standings(bot: MagicMock) -> VcStandings:
    standings = VcStandings()
    bot.cf_cache.ranklist_cache.generate_vc_ranklist = standings.generate_vc_ranklist
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest('FINISHED')
    return standings


def vc_member(member_id: int) -> MagicMock:
    member = MagicMock(spec=discord.Member, id=member_id)
    member.mention = f'<@{member_id}>'
    return member


BOT_USER_ID = 1_400_000_000_000_000_999
MESSAGE_IDS = itertools.count(1_600_000_000_000_000_001)


def http_error(status: int = 500) -> discord.HTTPException:
    response = MagicMock(status=status, reason='Failed')
    if status == 403:
        return discord.Forbidden(response, 'Missing Access')
    if status == 404:
        return discord.NotFound(response, 'Unknown Message')
    return discord.HTTPException(response, 'Failed')


def posted_message(embeds: list[discord.Embed], author_id: int = BOT_USER_ID) -> Any:
    return SimpleNamespace(
        id=next(MESSAGE_IDS), author=SimpleNamespace(id=author_id), embeds=embeds
    )


class VcChannel:
    """What the bot does in the rated virtual contest channel: each message
    sent, which is also the channel's history, each edit, and each read.
    """

    def __init__(self) -> None:
        self.messages: list[Any] = []
        self.edits: list[tuple[int, list[discord.Embed]]] = []
        self.deleted: set[int] = set()
        self.removed: list[int] = []
        # Raised by the sends to come, in order; None sends.
        self.send_errors: list[Exception | None] = []
        self.history_error: Exception | None = None
        self.reads: list[dt.datetime] = []

    async def send(
        self, content: str | None = None, *, embeds: list[discord.Embed], **_: Any
    ) -> Any:
        assert content is None
        error = self.send_errors.pop(0) if self.send_errors else None
        if error is not None:
            raise error
        message = posted_message(list(embeds))
        self.messages.append(message)
        return message

    def get_partial_message(self, message_id: int) -> Any:
        async def edit(*, content: str | None, embeds: list[discord.Embed]) -> None:
            assert content is None
            if message_id in self.deleted:
                raise http_error(404)
            self.edits.append((message_id, list(embeds)))

        async def delete() -> None:
            self.removed.append(message_id)

        return SimpleNamespace(id=message_id, edit=edit, delete=delete)

    def history(self, *, limit: int, after: dt.datetime) -> Any:
        self.reads.append(after)

        async def messages() -> Any:
            if self.history_error is not None:
                raise self.history_error
            for message in self.messages[:limit]:
                yield message

        return messages()


@pytest.fixture
def vc_channel(bot: MagicMock, guild: MagicMock) -> MagicMock:
    """The rated virtual contest channel, which the bot finds; what the bot
    does in it is kept in its ``fake``, a VcChannel.
    """
    channel = make_channel(BOT_CHANNEL_ID)
    channel.guild = guild
    guild.roles = []
    fake = VcChannel()
    channel.fake = fake
    channel.send = AsyncMock(side_effect=fake.send)
    channel.get_partial_message = fake.get_partial_message
    channel.history = fake.history
    members = {
        member_id: vc_member(member_id) for member_id in (MEMBER_ID, OTHER_ID, THIRD_ID)
    }
    guild.get_member.side_effect = members.get
    bot.get_channel.side_effect = {BOT_CHANNEL_ID: channel}.get
    bot.user = SimpleNamespace(id=BOT_USER_ID)
    return channel


def standings_rows(embeds: list[discord.Embed]) -> list[list[str]]:
    """The rows of the standings in ``embeds``, a standings message."""
    return [row for embed in embeds[1:] for row in data_lines(str(embed.description))]


def results_of(messages: list[Any]) -> list[Any]:
    """The messages of rated virtual contest results among ``messages``."""
    return [
        message
        for message in messages
        if message.embeds[0].author.name == 'Virtual contest results'
        or (message.embeds[0].title or '').endswith(', continued')
    ]


async def start_vc(user_db: UserDbConn, handles: Mapping[int, str | None]) -> int:
    """A rated virtual contest for the members with ``handles``, by id; a
    member with None has no handle.
    """
    await user_db.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    for member_id, handle in handles.items():
        if handle is not None:
            await user_db.set_handle(member_id, GUILD_ID, handle)
    vc_id = await user_db.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID, list(handles)
    )
    assert vc_id is not None
    return vc_id


async def tick(cog: Contests) -> None:
    """Run the rated virtual contest watcher once, as its task does every 5
    minutes.
    """
    task = cog._watch_rated_vcs_task
    assert isinstance(task, tasks.Task)
    await task.func(cog, None)


async def vc_rating(user_db: UserDbConn, member_id: int) -> int | None:
    return await user_db.get_vc_rating(str(member_id), default_if_not_exist=False)


def logged(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, bool]]:
    """What the cog logged: each record's level, text and whether it has a
    traceback.
    """
    return [
        (record.levelno, record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == 'Contests'
    ]


async def test_while_a_rated_virtual_contest_runs_its_standings_are_posted(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(
        user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob', THIRD_ID: None}
    )
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    clock.now = VC_START + 30 * 60

    await tick(cog)

    # One request for each member with a handle.
    assert sorted(submissions.requests) == ['alice', 'bob']
    [scored] = vc_standings.scored
    assert list(scored) == ['alice']
    # One message: a heading, then the rows.
    [message] = vc_channel.fake.messages
    heading = message.embeds[0]
    assert heading.author.name == 'Virtual contest standings'
    assert heading.footer.text == f'{VC_RANKLIST_NOTE}\nUpdated'
    assert heading.timestamp == dt.datetime.fromtimestamp(clock.now, dt.timezone.utc)
    assert standings_rows(message.embeds) == [['1', 'alice:#', '1', '+0']]
    assert 'delete_after' not in vc_channel.send.await_args.kwargs
    assert (await user_db.get_rated_vc(vc_id)).standings_message_id == str(message.id)
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]


async def test_at_its_end_a_rated_virtual_contest_saves_and_posts_the_ratings(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(
        user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob', THIRD_ID: None}
    )
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    vc_standings.deltas['alice'] = 40
    clock.now = VC_FINISH + 60

    await tick(cog)

    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    # Those who took no part leave it, so that it doesn't rate them.
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]
    # The standings, then the results below them.
    standings, results = vc_channel.fake.messages
    assert standings.embeds[0].author.name == 'Final standings'
    assert standings_rows(standings.embeds) == [['1', 'alice:#', '1', '+40']]
    [embed] = results.embeds
    assert embed.author.name == 'Virtual contest results'
    rating_changes = embed.fields[1]
    assert rating_changes.name == 'Rating changes'
    assert '1500 \N{HORIZONTAL BAR} **+40** \N{LONG RIGHTWARDS ARROW} 1540' in (
        str(rating_changes.value)
    )
    assert embed.footer.text == RATED_VC_RESULTS_FOOTER.format(
        vc_id=vc_id, part=1, parts=1
    )
    vc = await user_db.get_rated_vc(vc_id)
    assert vc.results_post == ResultsPost.DONE


@pytest.mark.parametrize(
    'error',
    [
        cf.HandleNotFoundError('handle: User with handle renamed not found', 'renamed'),
        cf.HandleInvalidError(
            'handle: Field should contain only Latin letters, digits, underscore '
            'or dash characters',
            'renamed',
        ),
    ],
    ids=['not found', 'invalid'],
)
async def test_a_handle_codeforces_does_not_know_takes_no_part(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: cf.TrueApiError,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'renamed'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    submissions.errors['renamed'] = error
    vc_standings.deltas['alice'] = 40
    clock.now = VC_FINISH + 60
    caplog.set_level(logging.INFO, logger='Contests')

    await tick(cog)

    assert sorted(submissions.requests) == ['alice', 'renamed']
    [(level, text, traceback)] = logged(caplog)
    assert (level, traceback) == (logging.INFO, False)
    assert text.startswith(f'Rated virtual contest {vc_id}: renamed took no part.')
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_a_submission_still_being_judged_keeps_the_contest_open(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [
        virtual_submission('alice', 10),
        virtual_submission('alice', 125, 'TESTING'),
    ]
    clock.now = VC_FINISH + 60

    await tick(cog)

    # Said in the standings, not in a message of its own.
    [message] = vc_channel.fake.messages
    assert message.embeds[0].description == 'Some submissions are still being judged.'
    assert message.embeds[0].author.name == 'Virtual contest standings'
    assert standings_rows(message.embeds)[0][1] == 'alice:#'
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]
    assert await vc_rating(user_db, MEMBER_ID) is None


async def test_submissions_after_its_end_count_for_nothing(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    # Alice started 40 minutes late: her virtual contest on Codeforces goes on
    # after the rated one has ended.
    await start_vc(user_db, {MEMBER_ID: 'alice'})
    started = VC_START + 40 * 60
    in_time = virtual_submission('alice', 10, started=started)
    submissions.by_handle['alice'] = [
        in_time,
        virtual_submission('alice', 115, started=started),
        virtual_submission('alice', 118, 'TESTING', started=started),
    ]
    vc_standings.deltas['alice'] = 25
    clock.now = VC_FINISH + 60

    await tick(cog)

    # Scored on a shorter contest, and not held open by the late submission
    # still being judged.
    [scored] = vc_standings.scored
    assert scored['alice'].submissions == (in_time,)
    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1525


async def test_a_member_may_start_up_to_10_minutes_before_it(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    # Alice started on Codeforces 10 minutes before the bot's command, and Bob
    # a second earlier still; both submitted after it.
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    submissions.by_handle['alice'] = [
        virtual_submission('alice', 15, started=VC_START - 10 * 60)
    ]
    submissions.by_handle['bob'] = [
        virtual_submission('bob', 15, started=VC_START - 10 * 60 - 1)
    ]
    vc_standings.deltas.update(alice=40, bob=-30)
    clock.now = VC_FINISH + 60

    await tick(cog)

    [scored] = vc_standings.scored
    assert list(scored) == ['alice']
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert await vc_rating(user_db, OTHER_ID) is None
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]


async def test_a_contest_that_ends_while_its_submissions_come_waits_a_tick(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    vc_standings.deltas['alice'] = 40
    clock.now = VC_FINISH - 1

    def time_passes() -> None:
        clock.now += 5

    submissions.answering = time_passes

    # Its submissions came from before its end, so they don't finish it.
    await tick(cog)
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]

    await tick(cog)
    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_a_finish_tried_again_after_a_failure_changes_each_rating_once(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    for handle in ('alice', 'bob'):
        submissions.by_handle[handle] = [virtual_submission(handle, 10)]
    vc_standings.deltas.update(alice=40, bob=-30)
    clock.now = VC_FINISH + 60
    # The database fails as the ratings are saved, all in one statement.
    executemany = user_db.database.executemany
    saves = itertools.count(1)

    async def failing_once(sql: str, params: Sequence[Any] = ()) -> Any:
        if 'SET rating' in sql and next(saves) == 1:
            raise sqlite3.OperationalError('disk I/O error')
        return await executemany(sql, params)

    monkeypatch.setattr(user_db.database, 'executemany', failing_once)

    await tick(cog)
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]
    # Nothing of the failed finish stays.
    assert await vc_rating(user_db, MEMBER_ID) is None
    assert await vc_rating(user_db, OTHER_ID) is None
    await tick(cog)

    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert await vc_rating(user_db, OTHER_ID) == 1470


async def test_a_contest_whose_channel_is_gone_finishes_an_hour_late_unposted(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bot.get_channel.return_value = None
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    vc_standings.deltas['alice'] = 40
    caplog.set_level(logging.INFO, logger='Contests')

    # It waits for its channel, without asking Codeforces anything.
    clock.now = VC_FINISH + 59 * 60
    await tick(cog)
    assert submissions.requests == []
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]

    clock.now = VC_FINISH + 61 * 60
    await tick(cog)

    # Its members' handles come from its server.
    assert sorted(submissions.requests) == ['alice', 'bob']
    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(MEMBER_ID)]
    assert logged(caplog) == [
        (logging.INFO, f'Rated virtual contest {vc_id} has no channel yet.', False),
        (
            logging.WARNING,
            f'Rated virtual contest {vc_id} finished without a post: its channel '
            'is gone.',
            False,
        ),
    ]


async def test_a_contest_unfinished_an_hour_after_its_end_is_warned_of_once(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.errors['alice'] = cf.ClientError()
    caplog.set_level(logging.INFO, logger='Contests')

    for minutes in (30, 55, 60, 65):
        clock.now = VC_FINISH + minutes * 60
        await tick(cog)

    error = "ClientError('Error connecting to Codeforces API')"
    not_updated = (
        logging.INFO,
        f'Rated virtual contest {vc_id} not updated. {error}',
        False,
    )
    assert logged(caplog) == [
        not_updated,
        not_updated,
        not_updated,
        (
            logging.WARNING,
            f'Rated virtual contest {vc_id} has not finished an hour after its '
            f'end; the last error: {error}',
            False,
        ),
        not_updated,
    ]


async def test_an_overdue_contest_that_did_not_fail_is_warned_of_without_an_error(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.errors['alice'] = cf.ClientError()
    clock.now = VC_FINISH + 30 * 60
    await tick(cog)
    # Codeforces answers again, but a submission is still being judged.
    del submissions.errors['alice']
    submissions.by_handle['alice'] = [virtual_submission('alice', 10, 'TESTING')]
    caplog.set_level(logging.WARNING, logger='Contests')

    clock.now = VC_FINISH + 60 * 60
    await tick(cog)

    assert logged(caplog) == [
        (
            logging.WARNING,
            f'Rated virtual contest {vc_id} has not finished an hour after its end',
            False,
        )
    ]


async def test_one_contest_s_failure_does_not_hold_the_others_back(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    down = await start_vc(user_db, {MEMBER_ID: 'alice'})
    broken = await start_vc(user_db, {OTHER_ID: 'bob'})
    await start_vc(user_db, {THIRD_ID: 'carol'})
    submissions.errors['alice'] = cf.ClientError()
    submissions.errors['bob'] = RuntimeError('broken')
    submissions.by_handle['carol'] = [virtual_submission('carol', 10)]
    clock.now = VC_START + 30 * 60
    caplog.set_level(logging.INFO, logger='Contests')

    await tick(cog)

    # A Codeforces failure is no bug: the next tick tries again.
    assert logged(caplog) == [
        (
            logging.INFO,
            f'Rated virtual contest {down} not updated. '
            "ClientError('Error connecting to Codeforces API')",
            False,
        ),
        (
            logging.WARNING,
            f"Rated virtual contest {broken} not updated. RuntimeError('broken')",
            True,
        ),
    ]
    [message] = vc_channel.fake.messages
    assert standings_rows(message.embeds)[0][1] == 'carol:#'


# Rated virtual contests: one standings message, and results posted once


async def test_the_standings_message_is_edited_on_each_tick(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    clock.now = VC_START + 30 * 60
    await tick(cog)
    [message] = vc_channel.fake.messages

    clock.now += 5 * 60
    submissions.by_handle['alice'].insert(0, virtual_submission('alice', 34))
    await tick(cog)

    # No new message: the first is edited, and says when.
    assert vc_channel.fake.messages == [message]
    [(edited, embeds)] = vc_channel.fake.edits
    assert edited == message.id
    assert embeds[0].timestamp == dt.datetime.fromtimestamp(clock.now, dt.timezone.utc)
    assert standings_rows(embeds) == [['1', 'alice:#', '2', '+0']]
    assert (await user_db.get_rated_vc(vc_id)).standings_message_id == str(message.id)


async def test_a_deleted_standings_message_is_posted_again(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_START + 30 * 60
    await tick(cog)
    [first] = vc_channel.fake.messages
    vc_channel.fake.deleted.add(first.id)

    await tick(cog)

    [_, second] = vc_channel.fake.messages
    assert (await user_db.get_rated_vc(vc_id)).standings_message_id == str(second.id)
    await tick(cog)
    assert len(vc_channel.fake.messages) == 2
    assert [edited for edited, _ in vc_channel.fake.edits] == [second.id]


def vc_people(guild: MagicMock, count: int) -> dict[int, str]:
    """``count`` members of the server, by id, with long handles."""
    handles = {
        MEMBER_ID + number: f'member{number:02}withalongname' for number in range(count)
    }
    members = {member_id: vc_member(member_id) for member_id in handles}
    guild.get_member.side_effect = members.get
    return handles


async def finish_vc(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    count: int,
) -> tuple[int, dict[int, str]]:
    """A rated virtual contest of ``count`` members, each with a different
    rating change, that ends; its id and the members' handles.
    """
    handles = vc_people(guild, count)
    vc_id = await start_vc(user_db, handles)
    for number, handle in enumerate(handles.values()):
        submissions.by_handle[handle] = [virtual_submission(handle, 10)]
        vc_standings.deltas[handle] = (number * 137) % 900 - 450
    clock.now = VC_FINISH + 60
    await tick(cog)
    return vc_id, handles


def check_within_discord_limits(message: Any) -> None:
    assert len(message.embeds) <= 10
    assert sum(len(embed) for embed in message.embeds) <= 6000
    for embed in message.embeds:
        assert len(embed.fields) <= 25
        assert len(embed.description or '') <= 4096
        assert all(len(str(field.value)) <= 1024 for field in embed.fields)


@pytest.mark.parametrize('count', [5, 10, 25, 30])
async def test_the_results_of_any_number_of_members_are_all_posted(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    count: int,
) -> None:
    vc_id, handles = await finish_vc(
        cog, user_db, guild, clock, submissions, vc_standings, count
    )

    standings, *results = vc_channel.fake.messages
    assert results_of(vc_channel.fake.messages) == results
    for message in [standings, *results]:
        check_within_discord_limits(message)
    # Each part says which it is, in its last embed.
    assert [message.embeds[-1].footer.text for message in results] == [
        RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id, part=part, parts=len(results))
        for part in range(1, len(results) + 1)
    ]
    rating_lines = [
        line
        for message in results
        for embed in message.embeds
        for field in embed.fields
        if str(field.name).startswith('Rating changes')
        for line in str(field.value).splitlines()
    ]
    # Every member's rating change, once.
    assert len(rating_lines) == count
    for handle in handles.values():
        assert sum(f'[{handle}]' in line for line in rating_lines) == 1
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE
    if count >= 25:
        assert len(results) > 1


async def test_the_final_standings_are_shown_before_the_ratings_are_saved(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    vc_standings.deltas['alice'] = 40
    clock.now = VC_START + 30 * 60
    await tick(cog)
    saved_by_then: list[int | None] = []
    get_partial_message = vc_channel.fake.get_partial_message

    def watched(message_id: int) -> Any:
        message = get_partial_message(message_id)
        edit = message.edit

        async def edit_then_note(**kwargs: Any) -> None:
            await edit(**kwargs)
            saved_by_then.append(await vc_rating(user_db, MEMBER_ID))

        message.edit = edit_then_note
        return message

    vc_channel.get_partial_message = watched
    clock.now = VC_FINISH + 60

    await tick(cog)

    assert saved_by_then == [None]
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert vc_channel.fake.edits[-1][1][0].author.name == 'Final standings'
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def restart(bot: MagicMock) -> Contests:
    """The cog as a restart loads it, on the same user.db."""
    return Contests(bot)


async def test_a_failed_results_post_is_tried_again_after_a_restart(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    vc_standings.deltas['alice'] = 40
    clock.now = VC_FINISH + 60
    # The standings are shown; the results fail.
    vc_channel.fake.send_errors = [None, http_error()]
    await tick(cog)
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.STARTED
    assert results_of(vc_channel.fake.messages) == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    submissions.requests.clear()

    await tick(await restart(bot))

    [results] = results_of(vc_channel.fake.messages)
    assert results.embeds[-1].footer.text == RATED_VC_RESULTS_FOOTER.format(
        vc_id=vc_id, part=1, parts=1
    )
    # From user.db alone: Codeforces isn't asked again.
    assert submissions.requests == []
    # From 10 minutes before the end, as clocks may differ.
    assert vc_channel.fake.reads == [
        dt.datetime.fromtimestamp(VC_FINISH - 10 * 60, dt.timezone.utc)
    ]
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE
    await tick(cog)
    assert len(results_of(vc_channel.fake.messages)) == 1


async def test_a_part_already_posted_is_never_posted_again(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    # The standings and the first part are sent; the second fails.
    vc_channel.fake.send_errors = [None, None, http_error()]
    vc_id, _ = await finish_vc(
        cog, user_db, guild, clock, submissions, vc_standings, 30
    )
    [first] = results_of(vc_channel.fake.messages)
    footer = first.embeds[-1].footer.text
    assert footer == RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id, part=1, parts=2)
    # Lookalikes: part 2 by someone else, and by the bot for another contest.
    lookalike = discord.Embed().set_footer(
        text=RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id, part=2, parts=2)
    )
    other = discord.Embed().set_footer(
        text=RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id + 1, part=2, parts=2)
    )
    vc_channel.fake.messages += [
        posted_message([lookalike], author_id=MEMBER_ID),
        posted_message([other]),
    ]
    sent_before = vc_channel.send.await_count

    await tick(await restart(bot))

    [second] = vc_channel.send.await_args_list[sent_before:]
    assert second.kwargs['embeds'][-1].footer.text == (
        RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id, part=2, parts=2)
    )
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_results_wait_while_the_channel_cannot_be_read(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    vc_channel.fake.send_errors = [None, http_error()]
    await tick(cog)
    vc_channel.fake.history_error = http_error(403)
    caplog.set_level(logging.WARNING, logger='Contests')

    await tick(cog)
    await tick(cog)

    # Nothing is resent unseen, and it is said once.
    assert results_of(vc_channel.fake.messages) == []
    [(level, text, _)] = logged(caplog)
    assert level == logging.WARNING
    assert text.startswith(
        f"The results of rated virtual contest {vc_id} aren't posted again until"
    )
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.STARTED

    vc_channel.fake.history_error = None
    await tick(cog)

    assert len(results_of(vc_channel.fake.messages)) == 1
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_results_all_posted_before_a_crash_are_only_marked_done(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    # The bot stops after the last part, before the post is marked done.
    mark = user_db.set_rated_vc_results_post

    async def stops(vc_id: int, state: ResultsPost) -> None:
        raise RuntimeError('stopped')

    monkeypatch.setattr(user_db, 'set_rated_vc_results_post', stops)
    await tick(cog)
    monkeypatch.setattr(user_db, 'set_rated_vc_results_post', mark)
    assert len(results_of(vc_channel.fake.messages)) == 1
    sent_before = vc_channel.send.await_count

    await tick(await restart(bot))

    assert vc_channel.send.await_count == sent_before
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_results_not_started_are_posted_without_reading_the_channel(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    # The ratings are saved, then the bot stops before posting anything.
    await user_db.record_rated_vc_results(vc_id, {str(MEMBER_ID): 40}, post=True)

    await tick(await restart(bot))

    assert len(results_of(vc_channel.fake.messages)) == 1
    assert vc_channel.fake.reads == []
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_a_post_that_fails_as_the_contest_ends_is_tried_on_the_next_tick(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    vc_channel.fake.send_errors = [None, http_error()]

    await tick(cog)
    assert vc_channel.send.await_count == 2  # tried once, this tick

    await tick(cog)

    assert len(results_of(vc_channel.fake.messages)) == 1
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_a_contest_its_members_all_left_posts_no_results(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_START + 30 * 60
    await cog.leave_rated_vc(vc_id, MEMBER_ID)

    await tick(cog)

    assert vc_channel.fake.messages == []
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_results_left_unposted_for_an_hour_are_warned_of_once(
    cog: Contests,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    error = http_error()
    vc_channel.fake.send_errors = [None, error, error, error, error]
    await tick(cog)
    caplog.set_level(logging.WARNING, logger='Contests')

    for minutes in (30, 61, 66):
        clock.now = VC_FINISH + minutes * 60
        await tick(cog)

    assert logged(caplog) == [
        (
            logging.WARNING,
            f'Rated virtual contest {vc_id} has not posted its results an hour '
            f'after its end; the last error: {error!r}',
            False,
        )
    ]


def test_standings_too_long_for_one_message_are_cut_with_a_note(
    cog: Contests, clock: Clock
) -> None:
    handles = [f'member_{number:03}_with_a_long_name' for number in range(200)]
    contest = make_contest('FINISHED')
    rows = [
        RanklistRow(
            party=Party(
                contestId=CONTEST_ID,
                members=[Member(handle=handle)],
                participantType='VIRTUAL',
                teamId=None,
                teamName=None,
                ghost=False,
                room=None,
                startTimeSeconds=VC_START,
            ),
            rank=rank,
            points=0.0,
            penalty=0,
            problemResults=[],
        )
        for rank, handle in enumerate(handles, start=1)
    ]
    ranklist = Ranklist(contest, [watermelon(contest)], rows, 0.0, is_rated=False)
    vc = SimpleNamespace(id=1, start_time=VC_START, finish_time=VC_FINISH)

    embeds = cog._make_vc_standings_embeds(
        vc, ranklist, handles, now=VC_START, judging=False, final=False
    )

    assert 1 < len(embeds) <= 10
    assert sum(len(embed) for embed in embeds) <= 6000
    shown = len(standings_rows(embeds))
    assert shown < 200
    assert embeds[0].fields[-1].value == f'The top {shown} of 200.'


def rating_lines_of(messages: list[Any]) -> list[str]:
    return [
        line
        for message in messages
        for embed in message.embeds
        for field in embed.fields
        if str(field.name).startswith('Rating changes')
        for line in str(field.value).splitlines()
    ]


async def test_a_retry_sends_the_parts_as_they_were_whatever_changed_since(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    # The standings and part 1 are sent; part 2 fails.
    vc_channel.fake.send_errors = [None, None, http_error()]
    _, handles = await finish_vc(
        cog, user_db, guild, clock, submissions, vc_standings, 30
    )
    # Then the first member listed leaves the server, and the rest move up.
    [first] = results_of(vc_channel.fake.messages)
    first_line = rating_lines_of([first])[0]
    [gone] = [
        member_id
        for member_id, handle in handles.items()
        if f'[{handle}]' in first_line
    ]
    members = {
        member_id: vc_member(member_id) for member_id in handles if member_id != gone
    }
    guild.get_member.side_effect = members.get

    await tick(await restart(bot))

    # Every rating change once: none lost, none twice.
    lines = rating_lines_of(results_of(vc_channel.fake.messages))
    assert len(lines) == 30
    for handle in handles.values():
        assert sum(f'[{handle}]' in line for line in lines) == 1


async def test_a_retry_posts_where_the_post_started(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    vc_channel.fake.send_errors = [None, None, http_error()]
    vc_id, _ = await finish_vc(
        cog, user_db, guild, clock, submissions, vc_standings, 30
    )
    # An admin moves the rated virtual contest channel meanwhile.
    elsewhere = make_channel(GENERAL_ID)
    elsewhere.send = AsyncMock()
    bot.get_channel.side_effect = {
        BOT_CHANNEL_ID: vc_channel,
        GENERAL_ID: elsewhere,
    }.get
    await user_db.set_rated_vc_channel(GUILD_ID, GENERAL_ID)

    await tick(await restart(bot))

    elsewhere.send.assert_not_awaited()
    footers = [
        message.embeds[-1].footer.text
        for message in results_of(vc_channel.fake.messages)
    ]
    assert footers == [
        RATED_VC_RESULTS_FOOTER.format(vc_id=vc_id, part=part, parts=2)
        for part in (1, 2)
    ]


async def test_a_retry_stops_reading_once_every_part_is_found(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    mark = user_db.set_rated_vc_results_post

    async def stops(vc_id: int, state: ResultsPost) -> None:
        raise RuntimeError('stopped')

    monkeypatch.setattr(user_db, 'set_rated_vc_results_post', stops)
    await tick(cog)
    monkeypatch.setattr(user_db, 'set_rated_vc_results_post', mark)
    # A busy channel since.
    vc_channel.fake.messages += [
        posted_message([discord.Embed(description='chat')], author_id=MEMBER_ID)
        for _ in range(1500)
    ]
    sent_before = vc_channel.send.await_count
    caplog.set_level(logging.WARNING, logger='Contests')
    caplog.clear()

    await tick(await restart(bot))

    # Found among the first messages read: nothing is given up.
    assert logged(caplog) == []
    assert vc_channel.send.await_count == sent_before
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_a_retry_gives_up_when_too_many_messages_came_since(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_FINISH + 60
    vc_channel.fake.send_errors = [None, http_error()]
    await tick(cog)
    vc_channel.fake.messages += [
        posted_message([discord.Embed(description='chat')], author_id=MEMBER_ID)
        for _ in range(1500)
    ]
    caplog.set_level(logging.WARNING, logger='Contests')

    await tick(await restart(bot))

    # It can't tell, so it sends nothing, says so, and stops trying.
    assert results_of(vc_channel.fake.messages) == []
    [(level, text, _)] = logged(caplog)
    assert level == logging.WARNING
    assert text.startswith(f'The results of rated virtual contest {vc_id} are given up')
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_a_leave_after_the_first_standings_still_rates_what_was_sent_by_then(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    # Alice started at VC_START + 1 minute: solved at 11, and again at 51.
    # Codeforces spells her handle in its own case.
    early = virtual_submission('Alice', 10)
    late = virtual_submission('Alice', 50)
    submissions.by_handle['alice'] = [early, late]
    submissions.by_handle['bob'] = [virtual_submission('bob', 20)]
    vc_standings.deltas.update(alice=-30, bob=30)
    clock.now = VC_START + 30 * 60
    await tick(cog)  # the first standings

    clock.now = VC_START + 40 * 60
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_LATE_TEXT
    assert await press_leave(cog, vc_id, alice) == RATED_VC_ALREADY_LEFT_TEXT
    assert sorted(await user_db.get_rated_vc_user_ids(vc_id)) == sorted(
        [str(MEMBER_ID), str(OTHER_ID)]
    )

    clock.now = VC_START + 45 * 60
    await tick(cog)
    [standings] = vc_channel.fake.messages
    edited, embeds = vc_channel.fake.edits[-1]
    assert edited == standings.id
    assert standings_rows(embeds) == [
        ['1', 'Alice', '(left):#', '1', '-30'],
        ['1', 'bob:#', '1', '+30'],
    ]
    assert vc_standings.scored[-1]['alice'].submissions == (early,)

    clock.now = VC_FINISH + 60
    await tick(cog)

    assert vc_standings.scored[-1]['alice'].submissions == (early,)
    assert await vc_rating(user_db, MEMBER_ID) == 1470
    assert await vc_rating(user_db, OTHER_ID) == 1530
    _, final = vc_channel.fake.edits[-1]
    assert final[0].author.name == 'Final standings'
    assert ['1', 'Alice', '(left):#', '1', '-30'] in standings_rows(final)


async def test_a_participation_started_after_leaving_takes_no_part(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    submissions.by_handle['alice'] = [
        virtual_submission('alice', 5, started=VC_START + 40 * 60)
    ]
    submissions.by_handle['bob'] = [virtual_submission('bob', 20)]
    vc_standings.deltas.update(alice=50, bob=30)
    clock.now = VC_START + 20 * 60
    await tick(cog)
    clock.now = VC_START + 30 * 60
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_LATE_TEXT

    clock.now = VC_FINISH + 60
    await tick(cog)

    assert 'alice' not in vc_standings.scored[-1]
    assert await vc_rating(user_db, MEMBER_ID) is None
    assert await user_db.get_rated_vc_user_ids(vc_id) == [str(OTHER_ID)]
    assert await vc_rating(user_db, OTHER_ID) == 1530


async def test_a_contest_everyone_left_late_finishes_and_rates_them(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, bob, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    submissions.by_handle['bob'] = [virtual_submission('bob', 20)]
    vc_standings.deltas.update(alice=-30, bob=30)
    clock.now = VC_START + 30 * 60
    await tick(cog)
    [standings] = vc_channel.fake.messages

    clock.now = VC_START + 35 * 60
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_LATE_TEXT
    assert await press_leave(cog, vc_id, bob) == RATED_VC_LEFT_LATE_TEXT
    # Kept, to be rated.
    assert vc_channel.fake.removed == []
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]

    # The next watch finishes it, long before its end.
    clock.now = VC_START + 40 * 60
    await tick(cog)

    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1470
    assert await vc_rating(user_db, OTHER_ID) == 1530
    first, results = vc_channel.fake.messages
    assert first.id == standings.id
    edited, final = vc_channel.fake.edits[-1]
    assert edited == standings.id
    assert final[0].author.name == 'Final standings'
    assert results_of([results]) == [results]


async def test_a_contest_everyone_left_late_ends_when_they_left_for_its_results(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    # Another server's contest, which keeps its end.
    other = await user_db.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID + 1, [THIRD_ID]
    )
    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    clock.now = VC_START + 30 * 60
    await tick(cog)
    clock.now = VC_START + 35 * 60
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_LATE_TEXT
    clock.now = VC_START + 40 * 60
    await tick(cog)
    assert len(results_of(vc_channel.fake.messages)) == 1

    # Its end is when it ended, so a retry of its results post looks for them
    # from 10 minutes before then, not from 10 minutes before its time.
    assert (await user_db.get_rated_vc(vc_id)).finish_time == VC_START + 40 * 60
    assert (await user_db.get_rated_vc(other)).finish_time == VC_FINISH
    await user_db.set_rated_vc_results_post(vc_id, ResultsPost.STARTED)
    clock.now = VC_START + 45 * 60
    await tick(cog)

    assert vc_channel.fake.reads == [
        dt.datetime.fromtimestamp(VC_START + 30 * 60, dt.timezone.utc)
    ]
    assert len(results_of(vc_channel.fake.messages)) == 1
    assert (await user_db.get_rated_vc(vc_id)).results_post == ResultsPost.DONE


async def test_a_contest_everyone_left_late_waits_for_its_judging(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.by_handle['alice'] = [virtual_submission('alice', 10, None)]
    vc_standings.deltas['alice'] = 40
    clock.now = VC_START + 30 * 60
    await tick(cog)
    clock.now = VC_START + 35 * 60
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_LATE_TEXT

    clock.now = VC_START + 40 * 60
    await tick(cog)
    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]
    assert await vc_rating(user_db, MEMBER_ID) is None

    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    clock.now = VC_START + 45 * 60
    await tick(cog)

    assert await user_db.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_standings_posted_while_the_last_member_left_freely_are_removed(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    vc_channel: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    leave = user_db.leave_rated_vc

    async def leave_as_a_watch_posts_standings(*args: Any, **kwargs: Any) -> Any:
        left = await leave(*args, **kwargs)
        await user_db.set_rated_vc_standings_message(vc_id, 777)
        return left

    monkeypatch.setattr(user_db, 'leave_rated_vc', leave_as_a_watch_posts_standings)

    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert vc_channel.fake.removed == [777]
    assert await user_db.get_ongoing_rated_vc_ids() == []


async def test_a_contest_staff_emptied_waits_for_its_end(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    clock.now = VC_START + 30 * 60
    await tick(cog)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())
    await type(cog)._unregistervc.callback(cog, ctx, alice)

    # Nobody in it isn't everyone having left: it isn't ended early.
    clock.now = VC_START + 35 * 60
    await tick(cog)

    assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]
    assert (await user_db.get_rated_vc(vc_id)).finish_time == VC_FINISH


async def test_ratedvc_leave_after_the_first_standings_says_it_still_rates(
    cog: Contests,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    clock.now = VC_START + 30 * 60
    await tick(cog)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).ratedvc_leave.callback(cog, ctx)

    assert sent_embed(ctx).description == RATED_VC_LEFT_LATE_TEXT
    assert str(MEMBER_ID) in await user_db.get_rated_vc_user_ids(vc_id)
    with pytest.raises(ContestCogError, match='left this rated virtual contest'):
        await type(cog).ratedvc_leave.callback(cog, ctx)


async def test_the_results_mention_the_rank_role_the_server_chose(
    cog: Contests, bot: MagicMock, user_db: UserDbConn, guild: MagicMock
) -> None:
    # Two roles named Expert: the results mention the one rank updates give.
    first = make_role(guild, 1_300_000_000_000_000_101, 'Expert')
    chosen = make_role(guild, 1_300_000_000_000_000_102, 'Expert')
    guild.roles = [first, chosen]
    guild.get_role.side_effect = {role.id: role for role in guild.roles}.get
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', chosen.id)
    guild.get_member.side_effect = {MEMBER_ID: vc_member(MEMBER_ID)}.get
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest('FINISHED')
    vc = SimpleNamespace(id=1, contest_id=CONTEST_ID)
    rows = [
        SimpleNamespace(
            user_id=str(MEMBER_ID), handle='alice', old_rating=None, new_rating=1700
        )
    ]

    [[embed]] = await cog._make_vc_results_parts(vc, guild, rows)

    rank_changes = str(embed.fields[0].value)
    assert chosen.mention in rank_changes
    assert first.mention not in rank_changes


# The contest list at start


def contest_cache(bot: MagicMock, contests: list[Contest]) -> None:
    """TLE's contest cache, holding ``contests``, as it is once loaded."""
    cache = MagicMock()
    cache.contests = list(contests)
    cache.get_contests_in_phase.side_effect = lambda phase: [
        contest for contest in cache.contests if contest.phase == phase
    ]
    bot.cf_cache.contest_cache = cache


def coming_contest() -> Contest:
    return Contest(
        id=CONTEST_ID,
        name=CONTEST_NAME,
        startTimeSeconds=int(time.time()) + 24 * 60 * 60,
        durationSeconds=7200,
        type='CF',
        phase='BEFORE',
        preparedBy=None,
    )


async def until(condition: Callable[[], bool]) -> None:
    """Wait until ``condition`` holds, as a listener's task gets to run."""
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError('never happened')


async def test_clist_future_answers_on_its_first_use_after_a_restart(
    cog: Contests,
    bot: MagicMock,
    guild: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The cache loaded, and refreshed, before the cog: no refresh comes now.
    contest_cache(bot, [coming_contest()])
    bot.event_sys = events.EventSystem()
    pages: list[Any] = []

    async def paginate(channel: Any, given: list[Any], **kwargs: Any) -> None:
        pages.extend(given)

    monkeypatch.setattr(contests.paginator, 'paginate', paginate)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await cog.cog_load()
    await type(cog).future.callback(cog, ctx)

    [(_, embed)] = pages
    assert CONTEST_NAME in str(embed.to_dict())


async def test_a_contest_cache_that_never_loaded_leaves_the_list_unknown(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    contest_cache(bot, [])
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await cog.cog_load()

    with pytest.raises(ContestCogError) as raised:
        await type(cog).future.callback(cog, ctx)
    assert str(raised.value) == (
        "The contest list isn't loaded yet. Try again in a minute."
    )


async def test_each_refresh_reloads_the_lists_and_the_reminders(
    cog: Contests, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    contest_cache(bot, [])
    bot.event_sys = events.EventSystem()
    reschedule = AsyncMock()
    monkeypatch.setattr(cog, '_reschedule_all_tasks', reschedule)
    await cog.cog_load()
    contest = coming_contest()
    bot.cf_cache.contest_cache.contests = [contest]

    bot.event_sys.dispatch(events.ContestListRefresh, [contest])
    await until(lambda: reschedule.await_count == 1)

    assert cog.future_contests == [contest]
    assert cog.start_time_map == {contest.startTimeSeconds: [contest]}


async def test_once_ready_it_schedules_the_reminders_of_every_server(
    cog: Contests, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before, the bot knew no server to remind.
    reschedule = AsyncMock()
    monkeypatch.setattr(cog, '_reschedule_all_tasks', reschedule)

    await cog.on_ready()
    await cog.on_ready()  # after a reconnect

    assert reschedule.await_count == 2
    assert cog._watch_rated_vcs_task.running


async def test_unloaded_it_stops_listening_and_watching(
    cog: Contests, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    contest_cache(bot, [])
    bot.event_sys = events.EventSystem()
    monkeypatch.setattr(cog, '_reschedule_all_tasks', AsyncMock())
    await cog.cog_load()
    await cog.on_ready()
    reminder = asyncio.create_task(asyncio.sleep(60))
    cog.task_map[GUILD_ID][(BOT_CHANNEL_ID, PINGS_ROLE_ID, 0, 60, ())] = reminder

    await cog.cog_unload()
    await asyncio.sleep(0)

    assert bot.event_sys.listeners_by_event[events.ContestListRefresh] == set()
    assert not cog._watch_rated_vcs_task.running
    assert reminder.cancelled()


async def test_it_loads_without_tles_caches(bot: MagicMock) -> None:
    # As in the boot tests, which leave TLE's caches out.
    del bot.cf_cache
    cog = Contests(bot)

    await cog.cog_load()

    assert cog.future_contests is None
    await cog.cog_unload()


async def test_two_reschedules_at_once_leave_one_set_of_reminders(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # The bot ready, and a refresh of the contest list, at the same moment:
    # each used to clear the reminders, then add its own after a read.
    await user_db.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60, 10])
    )
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: make_channel(BOT_CHANNEL_ID)}.get
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    bot.guilds = [guild]
    contest = coming_contest()
    cog.start_time_map[contest.startTimeSeconds].append(contest)

    await asyncio.gather(cog._reschedule_all_tasks(), cog._reschedule_all_tasks())

    # One reminder an hour before, one 10 minutes before.
    assert len(cog.task_map[GUILD_ID]) == 2
    await asyncio.sleep(0)
    reminders = cog.task_map[GUILD_ID].values()
    assert [task.cancelled() for task in reminders] == [False, False]


async def test_reminders_stay_while_their_server_cannot_be_seen(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # The bot reconnects while the server is unavailable: none of its channels
    # or roles are known. Its reminders still work, and are kept.
    await user_db.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60])
    )
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: make_channel(BOT_CHANNEL_ID)}.get
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    bot.guilds = [guild]
    contest = coming_contest()
    cog.start_time_map[contest.startTimeSeconds].append(contest)
    await cog._reschedule_all_tasks()
    [reminder] = cog.task_map[GUILD_ID].values()
    guild.unavailable = True
    guild.get_channel.side_effect = lambda channel_id: None

    await cog.on_ready()
    await asyncio.sleep(0)

    assert list(cog.task_map[GUILD_ID].values()) == [reminder]
    assert not reminder.cancelled()


@pytest.mark.parametrize('gone', ['channel', 'role'])
async def test_reminders_stop_once_their_channel_or_role_is_deleted(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    caplog: pytest.LogCaptureFixture,
    gone: str,
) -> None:
    # The server is there, but the channel or role is not: no more pings, and
    # an admin hears why, once.
    caplog.set_level(logging.INFO, logger='Contests')
    [reminder] = await plan_reminders(cog, user_db, start=tomorrow())
    if gone == 'channel':
        guild.get_channel.side_effect = lambda channel_id: None
    else:
        del roles[PINGS_ROLE_ID]

    await cog._reschedule_all_tasks()
    await cog._reschedule_all_tasks()  # the next refresh
    await asyncio.sleep(0)

    assert cog.task_map[GUILD_ID] == {}
    assert reminder.cancelled()
    problem = (
        f'Contest reminders of server KCPC ({GUILD_ID}): their {gone} is gone, so '
        'they stopped. Set them up again with ;remind here.'
    )
    assert warnings(caplog) == [problem]
    assert (logging.INFO, problem, False) in logged(caplog)


async def test_reminders_are_cleared_when_none_are_set_any_more(
    cog: Contests, bot: MagicMock, guild: MagicMock
) -> None:
    # ;remind clear: no settings, so whatever was scheduled goes.
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    contest = coming_contest()
    cog.start_time_map[contest.startTimeSeconds].append(contest)
    reminder = asyncio.create_task(asyncio.sleep(60))
    key = (BOT_CHANNEL_ID, PINGS_ROLE_ID, contest.startTimeSeconds, 3600, (CONTEST_ID,))
    cog.task_map[GUILD_ID][key] = reminder

    await cog._reschedule_tasks(GUILD_ID)
    await asyncio.sleep(0)

    assert cog.task_map[GUILD_ID] == {}
    assert reminder.cancelled()


# Contest reminders: checked when planned and when sent, kept across refreshes,
# and retried while Discord may not have taken them.

START = 2_000_000_000  # a contest's start, by the clock of these tests
OTHER_GUILD_ID = 1_100_000_000_000_000_002
OTHER_CHANNEL_ID = 1_200_000_000_000_000_002
OTHER_PINGS_ROLE_ID = 1_300_000_000_000_000_003
POSTING = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)


class FakeClock:
    """The time the cog reads, which moves on only as reminders wait: each
    wait lets the others start theirs, then ends at once, unless the clock is
    held (``going`` cleared). Each is recorded, and may run ``on_wait`` after.
    """

    def __init__(self) -> None:
        self.now = float(START - 2 * 60 * 60)
        self.waits: list[float] = []
        self.on_wait: Callable[[], None] | None = None
        self.going = asyncio.Event()
        self.going.set()

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        until = self.now + seconds
        await self.going.wait()
        await asyncio.sleep(0)
        self.now = max(self.now, until)
        if self.on_wait is not None:
            self.on_wait()


@pytest.fixture
def reminder_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(contests, 'time', SimpleNamespace(time=clock.time))
    monkeypatch.setattr(contests, '_sleep', clock.sleep)
    return clock


@pytest.fixture
def reminder_channel(
    bot: MagicMock, guild: MagicMock, pings_role: discord.Role
) -> MagicMock:
    """The channel of the server's reminders, where the bot has what it needs,
    in a server the bot sees.
    """
    channel = make_channel(BOT_CHANNEL_ID)
    channel.name = 'contests'
    channel.permissions_for.return_value = POSTING
    guild.name = 'KCPC'
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: channel}.get
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    bot.guilds = [guild]
    return channel


def contest_at(start: int, contest_id: int = CONTEST_ID) -> Contest:
    return Contest(
        id=contest_id,
        name=f'Codeforces Round {contest_id}',
        startTimeSeconds=start,
        durationSeconds=7200,
        type='CF',
        phase='BEFORE',
        preparedBy=None,
    )


async def plan_reminders(
    cog: Contests,
    user_db: UserDbConn,
    before: Sequence[int] = (60,),
    *,
    start: int = START,
) -> list['asyncio.Task[None]']:
    """Set the server's reminders up, ``before`` minutes before a contest at
    ``start``, and plan them; the server's reminders.
    """
    await user_db.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps(list(before))
    )
    cog.start_time_map.clear()
    cog.start_time_map[start] = [contest_at(start)]
    await cog._reschedule_all_tasks()
    return list(cog.task_map[GUILD_ID].values())


def tomorrow() -> int:
    """A contest's start a day from now, whose reminders wait in real time."""
    return int(time.time()) + 24 * 60 * 60


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [text for level, text, _ in logged(caplog) if level >= logging.WARNING]


def discord_error(
    cls: type[discord.HTTPException], status: int, text: str
) -> discord.HTTPException:
    return cls(MagicMock(status=status, reason='Reason'), text)


REMINDER = (
    f'Contest reminder 1 hr before Codeforces Round {CONTEST_ID} in server KCPC '
    f'({GUILD_ID})'
)


async def test_a_permission_missing_when_planned_is_warned_of_once(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An admin may fix it before the time, so the reminder is still planned.
    caplog.set_level(logging.INFO, logger='Contests')
    reminder_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True
    )

    [reminder] = await plan_reminders(cog, user_db, start=tomorrow())
    await cog._reschedule_all_tasks()  # the next refresh

    problem = (
        f'Contest reminders of server KCPC ({GUILD_ID}): the bot lacks Send '
        f'Messages, Embed Links in #contests ({BOT_CHANNEL_ID}), so they fail '
        'until it has them.'
    )
    assert warnings(caplog) == [problem]
    assert list(cog.task_map[GUILD_ID].values()) == [reminder]
    # Fixed, then broken again: warned of again.
    reminder_channel.permissions_for.return_value = POSTING
    await cog._reschedule_all_tasks()
    reminder_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True
    )
    await cog._reschedule_all_tasks()
    assert warnings(caplog) == [problem, problem]


async def test_a_role_that_cannot_be_pinged_is_warned_of_and_still_reminded(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    pings_role: discord.Role,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Someone made it unmentionable after ;remind here: the reminder goes
    # out, but pings nobody.
    pings_role.mentionable = False
    caplog.set_level(logging.INFO, logger='Contests')

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    assert warnings(caplog) == [
        f'Contest reminders of server KCPC ({GUILD_ID}): their role @Contest pings '
        f"({PINGS_ROLE_ID}) can't be pinged in #contests ({BOT_CHANNEL_ID}): it "
        "isn't mentionable, and the bot lacks Mention @everyone, @here and All "
        'Roles there. Allow anyone to mention it.'
    ]
    reminder_channel.send.assert_awaited_once()


async def test_a_role_that_becomes_unpingable_by_the_time_is_warned_of_once(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    pings_role: discord.Role,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reminders = await plan_reminders(cog, user_db, before=(60, 10))
    pings_role.mentionable = False

    await asyncio.gather(*reminders)

    [warning] = warnings(caplog)
    assert "can't be pinged" in warning
    assert reminder_channel.send.await_count == 2


@pytest.mark.parametrize('problem', ['channel', 'role', 'permission'])
async def test_a_reminder_that_cannot_be_posted_by_its_time_is_warned_of(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    # Planned when all was well, and broken before the time.
    [reminder] = await plan_reminders(cog, user_db)
    if problem == 'channel':
        guild.get_channel.side_effect = lambda channel_id: None
        cause = 'their channel is gone, so they stopped'
    elif problem == 'role':
        del roles[PINGS_ROLE_ID]
        cause = 'their role is gone, so they stopped'
    else:
        reminder_channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, embed_links=True
        )
        cause = f'the bot lacks Send Messages in #contests ({BOT_CHANNEL_ID})'

    await reminder

    [warning] = warnings(caplog)
    assert warning.startswith(f'{REMINDER} not sent: {cause}')
    reminder_channel.send.assert_not_awaited()


async def test_a_channel_that_cannot_take_posts_stops_the_reminders(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    category = MagicMock(spec=discord.CategoryChannel, id=BOT_CHANNEL_ID)
    category.name = 'contests'
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: category}.get

    assert await plan_reminders(cog, user_db) == []

    assert warnings(caplog) == [
        f'Contest reminders of server KCPC ({GUILD_ID}): their channel #contests '
        f"({BOT_CHANNEL_ID}) can't take posts, so they stopped. Set them up again "
        'with ;remind here.'
    ]


@pytest.mark.parametrize('settings', ['same', 'cleared'])
async def test_a_refresh_during_a_send_lets_it_finish(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    settings: str,
) -> None:
    # The contest list refreshes every 5 minutes as a contest nears: once,
    # each refresh cancelled the reminders, even one being sent.
    sent = asyncio.Event()
    release = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        sent.set()
        await release.wait()

    reminder_channel.send.side_effect = send
    [reminder] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)
    if settings == 'cleared':
        await user_db.clear_reminder_settings(GUILD_ID)

    await cog._reschedule_all_tasks()
    release.set()
    await asyncio.wait_for(reminder, 5)

    assert not reminder.cancelled()
    reminder_channel.send.assert_awaited_once()
    if settings == 'same':
        assert list(cog.task_map[GUILD_ID].values()) == [reminder]
    else:
        assert cog.task_map[GUILD_ID] == {}


async def test_a_refresh_keeps_the_reminders_whose_time_did_not_change(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
) -> None:
    start = tomorrow()
    await plan_reminders(cog, user_db, before=(60, 10), start=start)
    before = dict(cog.task_map[GUILD_ID])
    hour = (BOT_CHANNEL_ID, PINGS_ROLE_ID, start, 3600, (CONTEST_ID,))
    ten = (BOT_CHANNEL_ID, PINGS_ROLE_ID, start, 600, (CONTEST_ID,))

    await cog._reschedule_all_tasks()
    assert cog.task_map[GUILD_ID] == before
    # 20 minutes before, rather than 10: only that one changes.
    await plan_reminders(cog, user_db, before=(60, 20), start=start)
    await asyncio.sleep(0)

    twenty = (BOT_CHANNEL_ID, PINGS_ROLE_ID, start, 1200, (CONTEST_ID,))
    assert set(cog.task_map[GUILD_ID]) == {hour, twenty}
    assert cog.task_map[GUILD_ID][hour] is before[hour]
    assert before[ten].cancelled()


@pytest.mark.parametrize(
    'error',
    [
        discord_error(discord.DiscordServerError, 500, 'Internal Server Error'),
        discord_error(discord.HTTPException, 429, 'Too Many Requests'),
        asyncio.TimeoutError(),
        OSError('Connection reset'),
    ],
    ids=['500', '429', 'timeout', 'network'],
)
async def test_a_send_discord_may_not_have_taken_is_tried_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    reminder_channel.send.side_effect = [error, None]
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    # Each try has the same nonce: Discord drops a repeat of one it took.
    first, second = reminder_channel.send.await_args_list
    assert first.kwargs['nonce'] == second.kwargs['nonce']
    assert len(first.kwargs['nonce']) <= 25
    assert reminder_clock.waits == [3600, 30]
    assert warnings(caplog) == []


async def test_reminders_of_different_times_have_different_nonces(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    reminders = await plan_reminders(cog, user_db, before=(60, 10))

    await asyncio.gather(*reminders)

    first, second = reminder_channel.send.await_args_list
    assert first.kwargs['nonce'] != second.kwargs['nonce']


@pytest.mark.parametrize(
    'error',
    [
        discord_error(discord.Forbidden, 403, 'Missing Access'),
        discord_error(discord.NotFound, 404, 'Unknown Channel'),
    ],
    ids=['403', '404'],
)
async def test_a_send_discord_refused_is_warned_of_and_not_tried_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
    error: discord.HTTPException,
) -> None:
    reminder_channel.send.side_effect = error
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    reminder_channel.send.assert_awaited_once()
    assert warnings(caplog) == [
        f'{REMINDER} not sent: Discord refused it ({error.status} {error.text}).'
    ]


async def test_retries_stop_when_the_contest_starts(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tried_at: list[float] = []

    async def send(*args: Any, **kwargs: Any) -> None:
        tried_at.append(reminder_clock.now)
        raise discord_error(discord.DiscordServerError, 503, 'Service Unavailable')

    reminder_channel.send.side_effect = send
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    # From 30 seconds, doubling to 4 minutes; never at or after the start.
    assert reminder_clock.waits[1:6] == [30, 60, 120, 240, 240]
    assert set(reminder_clock.waits[5:]) == {240}
    assert max(tried_at) < START <= max(tried_at) + 240
    assert warnings(caplog) == [
        f'{REMINDER} not sent: Discord answered 503 Service Unavailable. The '
        'contest starts before another try.'
    ]


async def test_a_server_unavailable_at_the_time_is_tried_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    [reminder] = await plan_reminders(cog, user_db)
    guild.unavailable = True

    def back() -> None:
        # It is back once the first retry's wait is over.
        if len(reminder_clock.waits) == 2:
            guild.unavailable = False

    reminder_clock.on_wait = back

    await reminder

    reminder_channel.send.assert_awaited_once()
    assert reminder_clock.waits == [3600, 30]
    assert warnings(caplog) == []


async def test_an_unexpected_error_is_warned_of_with_its_traceback(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Such as one after the message was made: not tried again.
    reminder_channel.send.side_effect = ValueError('bad answer')
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    reminder_channel.send.assert_awaited_once()
    assert [entry for entry in logged(caplog) if entry[0] >= logging.WARNING] == [
        (logging.WARNING, f'{REMINDER} not sent: an unexpected error.', True)
    ]


async def test_a_reminder_no_longer_wanted_is_not_tried_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Cleared while it was being sent, and the send failed.
    sent = asyncio.Event()
    release = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        sent.set()
        await release.wait()
        raise discord_error(discord.DiscordServerError, 500, 'Internal Server Error')

    reminder_channel.send.side_effect = send
    [reminder] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)
    await user_db.clear_reminder_settings(GUILD_ID)
    await cog._reschedule_all_tasks()

    release.set()
    await asyncio.wait_for(reminder, 5)

    reminder_channel.send.assert_awaited_once()
    assert reminder_clock.waits == [3600]
    assert warnings(caplog) == []


def other_server(bot: MagicMock, guild: MagicMock) -> tuple[MagicMock, MagicMock]:
    """A second server with reminders, listed before the first; and its
    reminder channel.
    """
    other = MagicMock(spec=discord.Guild, id=OTHER_GUILD_ID)
    other.name = 'Other'
    other.unavailable = False
    other.me = MagicMock(spec=discord.Member)
    channel = make_channel(OTHER_CHANNEL_ID)
    channel.name = 'pings'
    channel.permissions_for.return_value = POSTING
    other.get_channel.side_effect = {OTHER_CHANNEL_ID: channel}.get
    other.get_role.side_effect = {
        OTHER_PINGS_ROLE_ID: make_role(other, OTHER_PINGS_ROLE_ID, 'Pings')
    }.get
    bot.get_guild.side_effect = {GUILD_ID: guild, OTHER_GUILD_ID: other}.get
    bot.guilds = [other, guild]
    return other, channel


@pytest.mark.parametrize('problem', ['deleted channel', 'unreadable settings'])
async def test_one_server_s_problem_when_planned_leaves_the_others_reminders(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    other, _ = other_server(bot, guild)
    if problem == 'deleted channel':
        other.get_channel.side_effect = lambda channel_id: None
        before = json.dumps([60])
    else:
        before = 'not json'
    await user_db.set_reminder_settings(
        OTHER_GUILD_ID, OTHER_CHANNEL_ID, OTHER_PINGS_ROLE_ID, before
    )

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    reminder_channel.send.assert_awaited_once()
    [warning] = warnings(caplog)
    assert f'server Other ({OTHER_GUILD_ID})' in warning


async def test_one_server_s_failed_send_leaves_the_others_reminders(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, other_channel = other_server(bot, guild)
    other_channel.send.side_effect = discord_error(
        discord.Forbidden, 403, 'Missing Access'
    )
    await user_db.set_reminder_settings(
        OTHER_GUILD_ID, OTHER_CHANNEL_ID, OTHER_PINGS_ROLE_ID, json.dumps([60])
    )
    # Both servers planned before the time moves on.
    reminder_clock.going.clear()

    [reminder] = await plan_reminders(cog, user_db)
    reminder_clock.going.set()
    [other_reminder] = cog.task_map[OTHER_GUILD_ID].values()
    await asyncio.gather(other_reminder, reminder)

    reminder_channel.send.assert_awaited_once()
    [warning] = warnings(caplog)
    assert f'server Other ({OTHER_GUILD_ID}) not sent' in warning


async def test_reminders_stop_when_the_bot_leaves_the_server(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    bot: MagicMock,
    guild: MagicMock,
) -> None:
    # Gone from the bot's servers, it would be tried again until the contest
    # started, as if it were only unavailable.
    [reminder] = await plan_reminders(cog, user_db, start=tomorrow())
    cog._reminder_problems[GUILD_ID] = {'a problem warned of'}
    bot.get_guild.side_effect = lambda guild_id: None

    await cog.on_guild_remove(guild)
    await asyncio.sleep(0)

    assert reminder.cancelled()
    assert GUILD_ID not in cog.task_map
    # Back one day, a problem is warned of anew.
    assert GUILD_ID not in cog._reminder_problems


def add_contest_at_start(cog: Contests, start: int = START) -> None:
    """A second contest at ``start``, as a refresh of the contest list finds."""
    cog.start_time_map[start] = [contest_at(start), contest_at(start, CONTEST_ID + 1)]


async def test_a_retry_replaced_by_a_refresh_goes_on_in_the_new_reminder(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Discord didn't take it, and before the next try a contest is added at
    # the same start: once, its replacement found its time gone, and quit.
    async def send(*args: Any, **kwargs: Any) -> None:
        if reminder_channel.send.await_count == 1:
            reminder_clock.going.clear()  # the retry waits
            raise discord_error(discord.DiscordServerError, 500, 'Internal Error')

    reminder_channel.send.side_effect = send
    [old] = await plan_reminders(cog, user_db)
    await until(lambda: len(reminder_clock.waits) == 2)

    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [new] = cog.task_map[GUILD_ID].values()
    reminder_clock.going.set()

    assert await asyncio.wait_for(new, 5)
    assert old.cancelled()
    first, second = reminder_channel.send.await_args_list
    assert first.kwargs['nonce'] == second.kwargs['nonce']
    assert len(second.kwargs['embed'].fields) == 2
    assert warnings(caplog) == []


@pytest.mark.parametrize('outcome', ['sent', 'failed'])
async def test_a_send_replaced_by_a_refresh_is_tried_again_only_if_it_failed(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    outcome: str,
) -> None:
    sent = asyncio.Event()
    release = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        if reminder_channel.send.await_count == 1:
            sent.set()
            await release.wait()
            if outcome == 'failed':
                raise discord_error(discord.DiscordServerError, 500, 'Internal Error')

    reminder_channel.send.side_effect = send
    [old] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)

    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [new] = cog.task_map[GUILD_ID].values()
    release.set()

    assert await asyncio.wait_for(new, 5)
    assert await old is (outcome == 'sent')
    tries = reminder_channel.send.await_args_list
    assert len(tries) == (1 if outcome == 'sent' else 2)
    assert {kwargs['nonce'] for _, kwargs in tries} == {tries[0].kwargs['nonce']}


async def test_a_reminder_replaced_before_its_time_waits_for_it(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    reminder_clock.going.clear()
    [old] = await plan_reminders(cog, user_db)

    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [new] = cog.task_map[GUILD_ID].values()
    reminder_clock.going.set()

    assert await asyncio.wait_for(new, 5)
    assert old.cancelled()
    reminder_channel.send.assert_awaited_once()
    assert reminder_clock.waits == [3600, 3600]


async def test_an_error_before_the_send_is_warned_of_with_its_traceback(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Not left in the task, to be logged only when it is collected.
    [reminder] = await plan_reminders(cog, user_db)
    guild.get_channel.side_effect = RuntimeError('broken')

    assert await reminder is False

    assert [entry for entry in logged(caplog) if entry[0] >= logging.WARNING] == [
        (logging.WARNING, f'{REMINDER} not sent: an unexpected error.', True)
    ]


async def test_reminders_post_in_a_stage_channel_s_chat(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # ;remind here takes any channel but a thread.
    stage = MagicMock(spec=discord.StageChannel, id=BOT_CHANNEL_ID)
    stage.name = 'stage'
    stage.send = AsyncMock()
    stage.permissions_for.return_value = POSTING
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: stage}.get

    [reminder] = await plan_reminders(cog, user_db)

    assert await reminder
    stage.send.assert_awaited_once()
    assert warnings(caplog) == []


async def test_a_role_the_bot_may_mention_anyway_is_no_problem(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    pings_role: discord.Role,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Not mentionable, but the bot may mention every role in the channel.
    pings_role.mentionable = False
    reminder_channel.permissions_for.return_value = POSTING | discord.Permissions(
        mention_everyone=True
    )

    await plan_reminders(cog, user_db, start=tomorrow())

    assert warnings(caplog) == []


async def test_reminders_cleared_and_set_again_warn_of_a_problem_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reminder_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True
    )
    await plan_reminders(cog, user_db, start=tomorrow())
    await user_db.clear_reminder_settings(GUILD_ID)
    await cog._reschedule_all_tasks()

    await plan_reminders(cog, user_db, start=tomorrow())

    assert len(warnings(caplog)) == 2


async def test_a_sent_reminder_replaced_by_a_refresh_is_not_sent_again(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    # Sent, then a contest is added at the same start: its time has come, but
    # the new reminder for that time must not post it again.
    [old] = await plan_reminders(cog, user_db)
    assert await asyncio.wait_for(old, 5)
    reminder_clock.now += 300

    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [new] = cog.task_map[GUILD_ID].values()

    assert await asyncio.wait_for(new, 5) is False
    reminder_channel.send.assert_awaited_once()


@pytest.mark.parametrize('outcome', ['sent', 'failed'])
async def test_two_refreshes_during_one_send_still_wait_for_it(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    outcome: str,
) -> None:
    # The reminder that took over is itself replaced while it waits: the
    # next one waits for the same send.
    sent = asyncio.Event()
    release = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        if reminder_channel.send.await_count == 1:
            sent.set()
            await release.wait()
            if outcome == 'failed':
                raise discord_error(discord.DiscordServerError, 500, 'Internal Error')

    reminder_channel.send.side_effect = send
    [old] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)
    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [first] = cog.task_map[GUILD_ID].values()
    cog.start_time_map[START] = [
        contest_at(START, contest_id)
        for contest_id in range(CONTEST_ID, CONTEST_ID + 3)
    ]

    await cog._reschedule_all_tasks()
    [second] = cog.task_map[GUILD_ID].values()
    for _ in range(10):
        await asyncio.sleep(0)
    assert reminder_channel.send.await_count == 1  # none while it is sent
    release.set()

    assert await asyncio.wait_for(second, 5)
    assert first.cancelled()
    assert reminder_channel.send.await_count == (1 if outcome == 'sent' else 2)


async def test_a_late_reminder_gives_the_time_left(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    # Discord fails for most of the hour: the reminder that goes out at last
    # doesn't say the contest is an hour away.
    sent_at: list[float] = []

    async def send(*args: Any, **kwargs: Any) -> None:
        if reminder_clock.now < START - 1000:
            raise discord_error(discord.DiscordServerError, 503, 'Unavailable')
        sent_at.append(reminder_clock.now)

    reminder_channel.send.side_effect = send
    [reminder] = await plan_reminders(cog, user_db)

    assert await reminder

    [at] = sent_at
    minutes = round((START - at) / 60)
    assert 1 < minutes < 20
    embed = reminder_channel.send.await_args.kwargs['embed']
    assert embed.description == f'About to start in {minutes} mins'


@pytest.mark.parametrize(
    ('cls', 'status'),
    [(discord.DiscordServerError, 502), (discord.Forbidden, 403)],
    ids=['retried', 'refused'],
)
async def test_a_long_error_from_discord_is_cut_short_in_the_log(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
    cls: type[discord.HTTPException],
    status: int,
) -> None:
    # Such as a proxy's error page, logged at each try.
    caplog.set_level(logging.INFO, logger='Contests')
    page = '<html>\n  <body>' + 'x' * 1000 + '</body>\n</html>'
    reminder_channel.send.side_effect = [discord_error(cls, status, page), None]
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    [text] = [text for _, text, _ in logged(caplog) if f'{status} <html>' in text]
    cut = contests._short(page)
    assert len(cut) == 200
    assert cut.startswith('<html> <body>xxx')
    assert cut.endswith('\N{HORIZONTAL ELLIPSIS}')
    assert cut in text
    assert 'x' * 300 not in text


async def test_a_kept_reminder_shows_the_contest_as_last_refreshed(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    # Renamed, and 15 minutes longer, at the same start: the reminder is
    # kept, and shows what the contest is now.
    reminder_clock.going.clear()
    [reminder] = await plan_reminders(cog, user_db)
    changed = contest_at(START)._replace(
        name='Codeforces Round 1950 (Div. 2)', durationSeconds=8100
    )
    cog.start_time_map[START] = [changed]

    await cog._reschedule_all_tasks()
    assert list(cog.task_map[GUILD_ID].values()) == [reminder]
    reminder_clock.going.set()
    assert await asyncio.wait_for(reminder, 5)

    [field] = reminder_channel.send.await_args.kwargs['embed'].fields
    assert field.name == 'Codeforces Round 1950 (Div. 2)'
    assert '2h 15m' in field.value


def test_a_reminder_just_before_the_start_says_one_minute(
    reminder_clock: FakeClock,
) -> None:
    # A try under 30 seconds before the start: not 'About to start in '.
    reminder_clock.now = START - 25

    assert contests._time_left(START, 3600) == 60
    embed = contests._reminder_embed([contest_at(START)], 60)
    assert embed.description == 'About to start in 1 min'


async def test_a_reminder_that_took_over_posts_nothing_once_the_contest_started(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The send it took over from failed only after the start: no 'About to
    # start in 1 min' once it has.
    sent = asyncio.Event()
    release = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        sent.set()
        await release.wait()
        raise discord_error(discord.DiscordServerError, 500, 'Internal Error')

    reminder_channel.send.side_effect = send
    [old] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)
    add_contest_at_start(cog)
    await cog._reschedule_all_tasks()
    [new] = cog.task_map[GUILD_ID].values()

    reminder_clock.now = START + 240
    release.set()

    assert await asyncio.wait_for(new, 5) is False
    assert await old is False
    reminder_channel.send.assert_awaited_once()
    assert warnings(caplog) == [
        f'Contest reminder 1 hr before Codeforces Round {CONTEST_ID}, Codeforces '
        f'Round {CONTEST_ID + 1} in server KCPC ({GUILD_ID}) not sent: the contest '
        'has started.'
    ]


async def test_reminders_of_a_server_left_while_disconnected_stop(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    guild: MagicMock,
) -> None:
    # Left while the bot was away: no guild_remove, only a server missing
    # once it is ready again.
    other, _ = other_server(bot, guild)
    await user_db.set_reminder_settings(
        OTHER_GUILD_ID, OTHER_CHANNEL_ID, OTHER_PINGS_ROLE_ID, json.dumps([60])
    )
    [kept] = await plan_reminders(cog, user_db, start=tomorrow())
    [gone] = cog.task_map[OTHER_GUILD_ID].values()
    cog._reminder_problems[OTHER_GUILD_ID] = {'a problem warned of'}
    bot.guilds = [guild]

    await cog.on_ready()
    await asyncio.sleep(0)

    assert gone.cancelled()
    assert OTHER_GUILD_ID not in cog.task_map
    assert OTHER_GUILD_ID not in cog._reminder_problems
    assert list(cog.task_map[GUILD_ID].values()) == [kept]
    assert not kept.cancelled()


async def test_a_reminder_being_sent_stops_when_the_cog_unloads(
    cog: Contests,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    # A refresh lets a send finish, but the cog going away doesn't.
    sent = asyncio.Event()

    async def send(*args: Any, **kwargs: Any) -> None:
        sent.set()
        await asyncio.Event().wait()

    reminder_channel.send.side_effect = send
    [reminder] = await plan_reminders(cog, user_db)
    await asyncio.wait_for(sent.wait(), 5)
    await user_db.clear_reminder_settings(GUILD_ID)
    await cog._reschedule_all_tasks()  # dropped, and left to finish
    assert cog.task_map[GUILD_ID] == {}

    await cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(reminder, 5)


async def test_the_lists_the_cog_sorts_are_copies_of_the_cache_s(
    cog: Contests, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cache's lists are shared, and its other readers count on their order
    # by start: once, the cog sorted the cache's own list of finished contests.
    from tle.util.cache.contest import ContestCache

    def contest(contest_id: int, phase: str, start: int, duration: int) -> Contest:
        return Contest(
            id=contest_id,
            name=f'Round {contest_id}',
            startTimeSeconds=start,
            durationSeconds=duration,
            type='CF',
            phase=phase,
            preparedBy=None,
        )

    long_ago = contest(1, 'FINISHED', 1_000_000, 2 * 60 * 60)
    lately = contest(2, 'FINISHED', 1_100_000, 2 * 60 * 60)
    coding = contest(3, 'CODING', 3_000_000, 2 * 60 * 60)
    testing = contest(4, 'SYSTEM_TEST', 2_990_000, 2 * 60 * 60)
    monkeypatch.setattr(cf_common, 'event_sys', events.EventSystem())
    cache = ContestCache(MagicMock())
    await cache._update([testing, lately, coding, long_ago], from_api=False)
    bot.cf_cache.contest_cache = cache

    assert cog._load_contest_lists()

    assert cog.finished_contests == [lately, long_ago]  # the last to end first
    assert cog.active_contests == [testing, coding]
    assert cache.get_contests_in_phase('FINISHED') == (long_ago, lately)
    assert cache.contests == (long_ago, lately, testing, coding)


# ALLOWED_GUILD_IDS: one that leaves the server out, one that lists it, and
# none, which lets the bot work everywhere.
ALLOW_LISTS = {
    'unlisted': frozenset({OTHER_GUILD_ID}),
    'listed': frozenset({GUILD_ID, OTHER_GUILD_ID}),
    'no list': frozenset(),
}


@pytest.mark.parametrize('allow_list', list(ALLOW_LISTS))
async def test_a_server_the_allow_list_leaves_out_gets_no_reminders(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    allow_list: str,
) -> None:
    # Planned while the server was listed; then the bot starts with the list
    # changed.
    await user_db.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60])
    )
    guild.get_channel.side_effect = {BOT_CHANNEL_ID: make_channel(BOT_CHANNEL_ID)}.get
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    bot.guilds = [guild]
    contest = coming_contest()
    cog.start_time_map[contest.startTimeSeconds].append(contest)
    await cog._reschedule_all_tasks()
    [planned] = cog.task_map[GUILD_ID].values()
    bot.access = AccessService(bot, allowed_guilds=ALLOW_LISTS[allow_list])

    await cog._reschedule_all_tasks()
    await asyncio.sleep(0)

    if allow_list == 'unlisted':
        assert cog.task_map[GUILD_ID] == {}
        assert planned.cancelled()
    else:
        assert list(cog.task_map[GUILD_ID].values()) == [planned]
        assert not planned.cancelled()
    # Kept, for if the server is listed again.
    assert await user_db.get_reminder_settings(GUILD_ID) is not None


async def test_the_reminder_problems_of_a_server_left_out_are_forgotten(
    cog: Contests,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # Its channel is gone, which is reported; then the bot ignores the server,
    # with no contest coming.
    await user_db.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60])
    )
    guild.get_channel.side_effect = lambda channel_id: None
    bot.get_guild.side_effect = {GUILD_ID: guild}.get
    bot.guilds = [guild]
    contest = coming_contest()
    cog.start_time_map[contest.startTimeSeconds].append(contest)
    await cog._reschedule_all_tasks()
    reported = GUILD_ID in cog._reminder_problems
    cog.start_time_map.clear()
    bot.access = AccessService(bot, allowed_guilds=ALLOW_LISTS['unlisted'])

    await cog._reschedule_all_tasks()

    assert reported
    assert GUILD_ID not in cog._reminder_problems


# Work a command starts but doesn't wait for waits for Codeforces as
# background work does, however long the queue


async def from_a_command(work: Callable[[], Awaitable[Any]]) -> Any:
    """``work``, done in a task counted as a command's, as the bot's
    before-invoke hook counts it.
    """

    async def command() -> Any:
        cf.calls_from_command()
        return await work()

    return await asyncio.create_task(command())


async def test_a_sign_up_started_by_ratedvc_waits_as_background_work(
    cog: Contests,
    guild: MagicMock,
    visited: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(contests, '_RATED_VC_SIGNUP_TIME', 0)
    counted: list[bool] = []

    async def start(signup: _SignUp) -> None:
        counted.append(cf._from_a_command())

    monkeypatch.setattr(cog, '_start_rated_vc', start)

    async def ratedvc() -> None:
        signup, _ = await open_signup(cog, guild)
        assert signup.task is not None
        # Still running: the sign-up would count as the command's otherwise.
        await asyncio.wait_for(signup.task, 5)

    await from_a_command(ratedvc)

    assert counted == [False]


async def test_a_reminder_planned_by_a_command_waits_as_background_work(
    cog: Contests, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[bool] = []

    async def send(*args: Any) -> bool:
        counted.append(cf._from_a_command())
        return True

    monkeypatch.setattr(cog, '_send_reminder_until_start', send)

    async def plan() -> bool:
        key = (GUILD_ID, BOT_CHANNEL_ID, START, 60, ())
        return await asyncio.create_task(
            cog._send_reminder(GUILD_ID, key, [], due=True)
        )

    assert await from_a_command(plan) is True
    assert counted == [False]
