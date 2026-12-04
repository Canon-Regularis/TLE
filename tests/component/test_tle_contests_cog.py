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
import itertools
import json
import logging
import sqlite3
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, call

import discord
import pytest
from discord.ext import commands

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
    RATED_VC_BUSY_TEXT,
    RATED_VC_CHANNEL_SET_TEXT,
    RATED_VC_CHECKING_TEXT,
    RATED_VC_CLOSED_TEXT,
    RATED_VC_CODEFORCES_TEXT,
    RATED_VC_ENDED_TEXT,
    RATED_VC_FULL_TEXT,
    RATED_VC_JOINED_TEXT,
    RATED_VC_LEFT_SIGNUP_TEXT,
    RATED_VC_LEFT_TEXT,
    RATED_VC_NAMES_TEXT,
    RATED_VC_NOBODY_TEXT,
    RATED_VC_NOTHING_TO_LEAVE_TEXT,
    RATED_VC_NOT_IN_TEXT,
    RATED_VC_NOT_JOINED_TEXT,
    RATED_VC_NO_HANDLE_TEXT,
    RATED_VC_OTHER_SIGNUP_TEXT,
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
from tle.util import codeforces_api as cf, codeforces_common as cf_common, tasks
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
from tle.util.db.user_db_conn import UserDbConn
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
    monkeypatch: pytest.MonkeyPatch, pings_role: discord.Role
) -> None:
    # The reminder is due a moment from now.
    monkeypatch.setattr(contests, 'time', SimpleNamespace(time=lambda: 1_000_000.0))
    channel = make_channel(BOT_CHANNEL_ID)

    await contests._send_reminder_at(
        channel, pings_role, [make_contest('BEFORE')], 3600, 1_000_000.001
    )

    channel.send.assert_awaited_once_with(
        pings_role.mention, embed=ANY, allowed_mentions=ANY
    )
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
    plt = MagicMock()
    monkeypatch.setattr(contests, 'plt', plt)
    monkeypatch.setattr(contests, 'gc', MagicMock(StrWrap=str))
    monkeypatch.setattr(contests.discord_common, 'attach_image', MagicMock())
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).vcrating.callback(cog, ctx, namesake, alice, namesake)

    assert [drawn.args[1] for drawn in plt.plot.call_args_list] == [
        (1300, 1350),
        (1600,),
    ]
    # Each with the rating they have now.
    assert plt.legend.call_args.args[0] == ['Alice (1350)', 'Alice (1600)']

    plt.reset_mock()
    await type(cog).vcrating.callback(cog, ctx)

    assert [drawn.args[1] for drawn in plt.plot.call_args_list] == [(1600,)]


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
        ranklist.delta_by_handle = {
            handle: self.deltas.get(handle, 0) for handle in participations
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


@pytest.fixture
def vc_channel(bot: MagicMock, guild: MagicMock) -> MagicMock:
    """The rated virtual contest channel, which the bot finds; posts in it are
    recorded.
    """
    channel = make_channel(BOT_CHANNEL_ID)
    channel.guild = guild
    members = {
        member_id: vc_member(member_id) for member_id in (MEMBER_ID, OTHER_ID, THIRD_ID)
    }
    guild.get_member.side_effect = members.get
    bot.get_channel.side_effect = {BOT_CHANNEL_ID: channel}.get
    return channel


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
    embed_post, standings_post = vc_channel.send.await_args_list
    assert embed_post.kwargs['embed'].footer.text == VC_RANKLIST_NOTE
    assert data_lines(standings_post.args[0]) == [['1', 'alice:#', '1', '+0']]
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
    results, standings_post = vc_channel.send.await_args_list
    embed = results.kwargs['embed']
    assert embed.author.name == 'Virtual contest results'
    assert '1500 \N{HORIZONTAL BAR} **+40** \N{LONG RIGHTWARDS ARROW} 1540' in (
        embed.fields[0].value
    )
    assert data_lines(standings_post.args[0]) == [['1', 'alice:#', '1', '+40']]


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

    alert, _, standings_post = vc_channel.send.await_args_list
    assert alert.kwargs['embed'].description == (
        'Some submissions are still being judged'
    )
    assert 'alice:#' in standings_post.args[0]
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
    assert 'carol:#' in vc_channel.send.await_args.args[0]
