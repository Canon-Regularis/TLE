"""Tests for TLE's Reminders cog (tle.cogs.reminders): the contest
reminders that ping a role before each Codeforces contest.

Commands run by calling their callbacks, as discord.py does once it has parsed
the arguments, with a real in-memory user database (the ``user_db`` fixture)
and, where channels matter, a real access service. Discord itself (contexts,
the server, its channels and members) is mocked, but roles are real
``discord.Role`` objects, so that the checks of which roles members may give
themselves run as they do in a server.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from tests.component.contests_common import (
    BOT_CHANNEL_ID,
    BOT_POSITION,
    BOT_ROLE_ID,
    CONTEST_ID,
    EVERYONE,
    EXTRA_PERMISSIONS,
    GUILD_ID,
    MEMBER_ID,
    MORE_THAN_EVERYONE,
    OTHER_ROLE_ID,
    PINGS_ROLE_ID,
    TLE_ROLE,
    TOO_HIGH,
    coming_contest,
    contest_cache,
    from_a_command,
    make_channel,
    make_ctx,
    make_member,
    make_role,
    make_thread,
    sent_embed,
    until,
)
from tests.kcpc.fakes import FakePublisher
from tle import constants
from tle.__main__ import TLEBot
from tle.access.help import describe_cooldown
from tle.access.service import AccessService
from tle.cogs import reminders
from tle.cogs.reminders import (
    KCPC_REMINDS_ON_TEXT,
    KCPC_REMINDS_TEXT,
    MAX_REMINDER_TIMES,
    NO_POSTABLE_REMINDER_TIMES_TEXT,
    NO_REMINDERS_TEXT,
    REMINDER_CHANNEL_GONE_TEXT,
    REMINDER_ROLE_GONE_TEXT,
    REMINDER_TIMES_TEXT,
    UNASSIGNABLE_REMINDER_ROLE_TEXT,
    UNSUITABLE_REMINDER_ROLE_TEXT,
    Reminders,
)
from tle.config import Settings
from tle.kcpc.core.clock import UTC, FakeClock as KcpcClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.ledger import DeliveryLedger
from tle.kcpc.core.migrations import open_database
from tle.kcpc.core.reminders import ReminderEngine
from tle.kcpc.core.settings import GuildSettingsRepo, default_registry
from tle.kcpc.features.contests.reminders import ContestReminders
from tle.kcpc.features.contests.repo import ContestInfo, ContestRepo
from tle.kcpc.features.contests.settings import CONTESTS, SPEC
from tle.util import (
    codeforces_api as cf,
    events,
)
from tle.util.codeforces_api import (
    Contest,
)
from tle.util.db.user_db_conn import UserDbConn
from tle.util.discord_common import NOT_IN_A_THREAD_MESSAGE
from tle.util.standings import (
    ContestCogError,
)


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by name, and no developer role, whatever the environment says."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_PURGATORY', 'Purgatory')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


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


@pytest.fixture
def bot(user_db: UserDbConn) -> MagicMock:
    """TLE's bot, without an access service until a test gives it one."""
    bot = MagicMock(spec=commands.Bot)
    bot.user_db = user_db
    bot.cf_cache = MagicMock()
    return bot


@pytest.fixture
async def cog(bot: MagicMock) -> AsyncIterator[Reminders]:
    cog = Reminders(bot)
    yield cog
    # Its reminders end with it.
    await cog.cog_unload()


# The access rules decide


def test_the_access_rules_alone_decide_who_may_use_each_command(
    cog: Reminders,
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


def test_no_reminder_command_has_a_cooldown(cog: Reminders) -> None:
    cooldowns = {
        command.qualified_name: describe_cooldown(command)
        for command in cog.walk_commands()
        if command.cooldown is not None
    }

    assert cooldowns == {}


async def test_a_refusal_is_answered_by_the_cog(
    cog: Reminders, guild: MagicMock
) -> None:
    # /remind on in a server without reminders.
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).on.callback(cog, ctx)
    await cog.cog_command_error(ctx, refused.value)

    # Answered by the cog, not left to the bot's handler, which would log it.
    assert getattr(refused.value, 'handled', False)
    assert ctx.send.await_args.kwargs['embed'].description == NO_REMINDERS_TEXT


# Contest reminders


async def test_a_contest_reminder_pings_its_role_and_nobody_else(
    cog: Reminders,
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
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).here.callback(cog, ctx, pings_role, 10, 60)

    settings = await user_db.reminders.get_reminder_settings(GUILD_ID)
    assert settings is not None
    channel_id, role_id, before = settings
    assert (int(channel_id), int(role_id)) == (BOT_CHANNEL_ID, PINGS_ROLE_ID)
    assert json.loads(before) == [60, 10]
    assert sent_embed(ctx).description == (
        'Reminder settings saved. `/remind settings` shows them.'
    )


@pytest.mark.parametrize(
    'before',
    [
        (),
        (0,),
        (60, -5),
        (reminders.MAX_REMINDER_MINUTES + 1,),
        (10, int('9' * 400)),
        # One more than the most times a channel takes.
        tuple(range(1, MAX_REMINDER_TIMES + 2)),
    ],
)
async def test_remind_here_refuses_a_time_it_cannot_post_at(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    before: tuple[int, ...],
) -> None:
    # A time of hundreds of digits overflowed the float that schedules it.
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, pings_role, *before)

    assert str(refused.value) == REMINDER_TIMES_TEXT
    assert REMINDER_TIMES_TEXT == (
        'Give from 1 to 10 times to post reminders, each a number of minutes '
        'from 1 to 43200 (30 days).'
    )
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None


@pytest.mark.parametrize(
    ('before', 'answer'),
    [
        ((60, 10, 60), 'Give each time once: 60 is given more than once.'),
        ((5, 60, 5, 60, 60), 'Give each time once: 5, 60 are given more than once.'),
    ],
)
async def test_remind_here_refuses_a_time_given_twice(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    before: tuple[int, ...],
    answer: str,
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, pings_role, *before)

    assert str(refused.value) == answer
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None


async def test_remind_here_takes_the_most_times(
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())
    before = range(1, MAX_REMINDER_TIMES + 1)

    await type(cog).here.callback(cog, ctx, pings_role, *before)

    settings = await user_db.reminders.get_reminder_settings(GUILD_ID)
    assert settings is not None
    assert json.loads(settings[2]) == sorted(before, reverse=True)


@pytest.mark.parametrize(
    ('stored', 'shown'),
    [
        # Stored before ;remind here limited them: as many as fit, then a count.
        ([43200] * 300 + list(range(1, 400)), None),
        # Too far ahead to post, so never scheduled: left out.
        ([int('9' * 1000), 60, 60, 10], '60, 10 minutes before each contest'),
        ([int('9' * 1000), 0], NO_POSTABLE_REMINDER_TIMES_TEXT),
    ],
    ids=['many', 'too far', 'none postable'],
)
async def test_remind_settings_fit_times_stored_before_the_limits(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    stored: list[int],
    shown: str | None,
) -> None:
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps(stored)
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).settings.callback(cog, ctx)

    embed = sent_embed(ctx)
    assert len(embed) <= 6000
    assert all(len(field.value or '') <= 1024 for field in embed.fields)
    before = embed.fields[-1].value
    assert before is not None
    if shown is not None:
        assert before == shown
    else:
        # 43200 once, then 1 to 399: what fits, and how many are left out.
        assert before.startswith('43200, 1, 2, 3, ')
        listed, more = before.removesuffix(' more minutes before each contest').split(
            ', …and '
        )
        assert len(listed.split(', ')) + int(more) == 400


async def test_a_time_stored_too_far_ahead_is_not_scheduled(
    cog: Reminders,
    user_db: UserDbConn,
    reminder_clock: 'FakeClock',
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Stored before ;remind here refused it, it overflowed the float that
    # schedules it, and each contest warned of it.
    [reminder] = await plan_reminders(cog, user_db, before=(60, int('9' * 400)))

    await reminder

    reminder_channel.send.assert_awaited_once()
    assert reminder_clock.waits == [3600]
    assert warnings(caplog) == []


async def test_remind_here_takes_a_reminder_30_days_before(
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).here.callback(cog, ctx, pings_role, 1, 43200)

    settings = await user_db.reminders.get_reminder_settings(GUILD_ID)
    assert settings is not None
    assert json.loads(settings[2]) == [43200, 1]


async def test_remind_here_refuses_a_thread(
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    # Once the thread closed, /remind settings said the channel no longer
    # exists, and every reminder failed.
    ctx = make_ctx(guild, make_thread(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).here.callback(cog, ctx, pings_role, 10, 60)

    assert str(refused.value) == NOT_IN_A_THREAD_MESSAGE
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None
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
    cog: Reminders,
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
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None
    ctx.send.assert_not_awaited()


@pytest.mark.parametrize(
    ('command', 'answer'),
    [('settings', REMINDER_CHANNEL_GONE_TEXT), ('on', REMINDER_ROLE_GONE_TEXT)],
)
async def test_settings_kept_from_before_migration_11_without_values_read_as_gone(
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, command: str, answer: str
) -> None:
    # Migration 11 keeps such a row; its channel, role and times are NULL.
    await user_db.database.execute(
        'INSERT INTO reminder (guild_id) VALUES (?)', (GUILD_ID,)
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await getattr(type(cog), command).callback(cog, ctx)

    assert str(refused.value) == answer


async def test_remind_on_gives_you_the_reminder_role(
    cog: Reminders, user_db: UserDbConn, guild: MagicMock, pings_role: discord.Role
) -> None:
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, '[60]'
    )
    member = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).on.callback(cog, ctx)

    member.add_roles.assert_awaited_once_with(pings_role, reason=ANY)


@pytest.mark.parametrize('command', ['on', 'off'])
async def test_remind_on_and_off_need_you_still_in_the_server(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    command: str,
) -> None:
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, '[60]'
    )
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
    cog: Reminders,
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
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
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
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[[MagicMock], discord.Role],
    problem: str,
) -> None:
    role = make(guild)
    roles[role.id] = role
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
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
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[[MagicMock], discord.Role],
) -> None:
    # It can't be handed out any more, but the pings must still stop.
    role = make(guild)
    roles[role.id] = role
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
    member = make_member(role)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).off.callback(cog, ctx)

    member.remove_roles.assert_awaited_once_with(role, reason=ANY)
    assert sent_embed(ctx).description == (
        'Successfully unsubscribed from contest reminders'
    )


async def test_remind_off_without_the_role_says_so_whatever_the_role(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
) -> None:
    role = tle_role(guild)
    roles[role.id] = role
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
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
    cog: Reminders,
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
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None
    # Checking chose nothing: the role named after the rank isn't kept.
    stored = {} if make is named_rank_role else {'rank:expert': OTHER_ROLE_ID}
    assert await user_db.get_bot_roles(GUILD_ID) == stored
    ctx.send.assert_not_awaited()


async def test_remind_here_refuses_a_role_named_after_a_rank_if_several_are(
    cog: Reminders,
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
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is None


@RANK_ROLES
async def test_remind_on_refuses_a_reminder_role_that_became_a_rank_role(
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[..., Awaitable[discord.Role]],
) -> None:
    # An admin made the reminder role a rank's role after choosing it.
    role = await make(guild, roles, user_db)
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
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
    cog: Reminders,
    user_db: UserDbConn,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    make: Callable[..., Awaitable[discord.Role]],
) -> None:
    # Dropping it only lowers what a member shows, and undoes a self-given rank.
    role = await make(guild, roles, user_db)
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, role.id, '[60]'
    )
    member = make_member(role)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), member)

    await type(cog).off.callback(cog, ctx)

    member.remove_roles.assert_awaited_once_with(role, reason=ANY)


def logged(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, bool]]:
    """What the cog logged: each record's level, text and whether it has a
    traceback.
    """
    return [
        (record.levelno, record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == 'Reminders'
    ]


# The contest list and the bot's events


async def test_each_refresh_reloads_the_reminders(
    cog: Reminders, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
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

    assert cog.start_time_map == {contest.startTimeSeconds: [contest]}


async def test_the_start_times_known_as_it_loads_are_planned_once_ready(
    cog: Reminders, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cache loaded, and refreshed, before the cog: no refresh comes now.
    contest = coming_contest()
    contest_cache(bot, [contest])
    reschedule = AsyncMock()
    monkeypatch.setattr(cog, '_reschedule_all_tasks', reschedule)

    await cog.cog_load()
    await cog.on_ready()

    assert cog.start_time_map == {contest.startTimeSeconds: [contest]}
    reschedule.assert_awaited_once()


async def test_only_standard_contests_still_to_come_get_reminders(
    cog: Reminders, bot: MagicMock
) -> None:
    contest = coming_contest()
    fools = contest._replace(id=CONTEST_ID + 1, name='April Fools Day Contest')
    running = contest._replace(id=CONTEST_ID + 2, startTimeSeconds=1, phase='CODING')
    over = contest._replace(id=CONTEST_ID + 3, startTimeSeconds=2, phase='FINISHED')
    contest_cache(bot, [contest, fools, running, over])

    await cog.cog_load()

    assert cog.start_time_map == {contest.startTimeSeconds: [contest]}


def test_it_listens_for_the_bot_ready_and_for_leaving_a_server(
    cog: Reminders,
) -> None:
    listeners = sorted(name for name, _ in cog.get_listeners())

    assert listeners == ['on_guild_remove', 'on_ready']


async def test_once_ready_it_schedules_the_reminders_of_every_server(
    cog: Reminders, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before, the bot knew no server to remind.
    reschedule = AsyncMock()
    monkeypatch.setattr(cog, '_reschedule_all_tasks', reschedule)

    await cog.on_ready()
    await cog.on_ready()  # after a reconnect

    assert reschedule.await_count == 2


async def test_unloaded_it_stops_listening_and_reminding(
    cog: Reminders, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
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
    assert reminder.cancelled()


async def test_it_loads_without_tles_caches(bot: MagicMock) -> None:
    # As in the boot tests, which leave TLE's caches out.
    del bot.cf_cache
    cog = Reminders(bot)

    await cog.cog_load()

    assert cog.start_time_map == {}
    await cog.cog_unload()


async def test_two_reschedules_at_once_leave_one_set_of_reminders(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # The bot ready, and a refresh of the contest list, at the same moment:
    # each used to clear the reminders, then add its own after a read.
    await user_db.reminders.set_reminder_settings(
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
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # The bot reconnects while the server is unavailable: none of its channels
    # or roles are known. Its reminders still work, and are kept.
    await user_db.reminders.set_reminder_settings(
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
    cog: Reminders,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    guild: MagicMock,
    roles: dict[int, discord.Role],
    caplog: pytest.LogCaptureFixture,
    gone: str,
) -> None:
    # The server is there, but the channel or role is not: no more pings, and
    # an admin hears why, once.
    caplog.set_level(logging.INFO, logger='Reminders')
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
    cog: Reminders, bot: MagicMock, guild: MagicMock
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
    monkeypatch.setattr(reminders, 'time', SimpleNamespace(time=clock.time))
    monkeypatch.setattr(reminders, '_sleep', clock.sleep)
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
    cog: Reminders,
    user_db: UserDbConn,
    before: Sequence[int] = (60,),
    *,
    start: int = START,
) -> list['asyncio.Task[None]']:
    """Set the server's reminders up, ``before`` minutes before a contest at
    ``start``, and plan them; the server's reminders.
    """
    await user_db.reminders.set_reminder_settings(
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
    cog: Reminders,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An admin may fix it before the time, so the reminder is still planned.
    caplog.set_level(logging.INFO, logger='Reminders')
    reminder_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True
    )

    [reminder] = await plan_reminders(cog, user_db, start=tomorrow())
    await cog._reschedule_all_tasks()  # the next refresh

    problem = (
        f'Contest reminders of server KCPC ({GUILD_ID}): the bot lacks Send '
        f'Messages and Embed Links in #contests ({BOT_CHANNEL_ID}), so they fail '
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
    cog: Reminders,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    pings_role: discord.Role,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Someone made it unmentionable after ;remind here: the reminder goes
    # out, but pings nobody.
    pings_role.mentionable = False
    caplog.set_level(logging.INFO, logger='Reminders')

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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
        await user_db.reminders.clear_reminder_settings(GUILD_ID)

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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    await user_db.reminders.clear_reminder_settings(GUILD_ID)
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
    cog: Reminders,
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
    await user_db.reminders.set_reminder_settings(
        OTHER_GUILD_ID, OTHER_CHANNEL_ID, OTHER_PINGS_ROLE_ID, before
    )

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    reminder_channel.send.assert_awaited_once()
    [warning] = warnings(caplog)
    assert f'server Other ({OTHER_GUILD_ID})' in warning


async def test_one_server_s_failed_send_leaves_the_others_reminders(
    cog: Reminders,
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
    await user_db.reminders.set_reminder_settings(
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
    cog: Reminders,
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


def add_contest_at_start(cog: Reminders, start: int = START) -> None:
    """A second contest at ``start``, as a refresh of the contest list finds."""
    cog.start_time_map[start] = [contest_at(start), contest_at(start, CONTEST_ID + 1)]


async def test_a_retry_replaced_by_a_refresh_goes_on_in_the_new_reminder(
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reminder_channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True
    )
    await plan_reminders(cog, user_db, start=tomorrow())
    await user_db.reminders.clear_reminder_settings(GUILD_ID)
    await cog._reschedule_all_tasks()

    await plan_reminders(cog, user_db, start=tomorrow())

    assert len(warnings(caplog)) == 2


async def test_a_sent_reminder_replaced_by_a_refresh_is_not_sent_again(
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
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
    cog: Reminders,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
    cls: type[discord.HTTPException],
    status: int,
) -> None:
    # Such as a proxy's error page, logged at each try.
    caplog.set_level(logging.INFO, logger='Reminders')
    page = '<html>\n  <body>' + 'x' * 1000 + '</body>\n</html>'
    reminder_channel.send.side_effect = [discord_error(cls, status, page), None]
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    [text] = [text for _, text, _ in logged(caplog) if f'{status} <html>' in text]
    cut = reminders._short(page)
    assert len(cut) == 200
    assert cut.startswith('<html> <body>xxx')
    assert cut.endswith('\N{HORIZONTAL ELLIPSIS}')
    assert cut in text
    assert 'x' * 300 not in text


async def test_a_kept_reminder_shows_the_contest_as_last_refreshed(
    cog: Reminders,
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

    assert reminders._time_left(START, 3600) == 60
    embed = reminders._reminder_embed([contest_at(START)], 60)
    assert embed.description == 'About to start in 1 min'


async def test_a_reminder_that_took_over_posts_nothing_once_the_contest_started(
    cog: Reminders,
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
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_channel: MagicMock,
    guild: MagicMock,
) -> None:
    # Left while the bot was away: no guild_remove, only a server missing
    # once it is ready again.
    other, _ = other_server(bot, guild)
    await user_db.reminders.set_reminder_settings(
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
    cog: Reminders,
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
    await user_db.reminders.clear_reminder_settings(GUILD_ID)
    await cog._reschedule_all_tasks()  # dropped, and left to finish
    assert cog.task_map[GUILD_ID] == {}

    await cog.cog_unload()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(reminder, 5)


# ALLOWED_GUILD_IDS: one that leaves the server out, one that lists it, and
# none, which lets the bot work everywhere.
ALLOW_LISTS = {
    'unlisted': frozenset({OTHER_GUILD_ID}),
    'listed': frozenset({GUILD_ID, OTHER_GUILD_ID}),
    'no list': frozenset(),
}


@pytest.mark.parametrize('allow_list', list(ALLOW_LISTS))
async def test_a_server_the_allow_list_leaves_out_gets_no_reminders(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    allow_list: str,
) -> None:
    # Planned while the server was listed; then the bot starts with the list
    # changed.
    await user_db.reminders.set_reminder_settings(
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
    assert await user_db.reminders.get_reminder_settings(GUILD_ID) is not None


async def test_the_reminder_problems_of_a_server_left_out_are_forgotten(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
) -> None:
    # Its channel is gone, which is reported; then the bot ignores the server,
    # with no contest coming.
    await user_db.reminders.set_reminder_settings(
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


async def test_a_reminder_planned_by_a_command_waits_as_background_work(
    cog: Reminders, monkeypatch: pytest.MonkeyPatch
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


# One post for each Codeforces round: where KCPC's contest reminders post
# Codeforces rounds, these step back (#73)


class DeliveringPublisher(FakePublisher):
    """A ``FakePublisher`` whose ``can_post`` says whether its channel takes
    posts: after ``break_channel``, it doesn't, and its next post is
    UNDELIVERABLE, as DiscordPublisher's is in a channel that is gone or
    lacks a permission.
    """

    deliverable = True

    def can_post(self, guild_id: int, channel_id: int) -> bool:
        return self.deliverable

    def break_channel(self) -> None:
        self.deliverable = False
        self.undeliverable_next(reason='channel-missing')


class Kcpc:
    """KCPC's contest reminders as they run in the bot, on a real kcpc.db: its
    settings, ledger and engine, with the contests feature's source over one
    Codeforces round at START. Posts go to a ``FakePublisher``, which, like
    the real one, posts nothing for a server whose feature is off or has no
    channel.
    """

    def __init__(self, db: Database) -> None:
        start = datetime.fromtimestamp(START, UTC)
        self.start = start
        # An hour before the round: when KCPC's one reminder is due.
        self.clock = KcpcClock(start - timedelta(hours=1), io_grace=0)
        registry = default_registry()
        registry.register(SPEC, replace=True)
        self.guild_settings = GuildSettingsRepo(db, self.clock, registry)
        ledger = DeliveryLedger(db, self.clock)
        self.publisher = DeliveringPublisher(
            self.guild_settings, ledger, clock=self.clock
        )
        self.reminders = ReminderEngine(
            self.guild_settings, ledger, self.publisher, self.clock
        )
        self.repo = ContestRepo(db, tz=UTC)
        self.source = ContestReminders(self.repo)

    async def add_round(self) -> None:
        await self.repo.add(
            [
                ContestInfo(
                    platform='codeforces',
                    external_id=str(CONTEST_ID),
                    name=f'Codeforces Round {CONTEST_ID}',
                    start=self.start,
                    start_date=None,
                    end=self.start + timedelta(hours=2),
                    url=f'https://codeforces.com/contests/{CONTEST_ID}',
                )
            ],
            now=self.start - timedelta(days=1),
        )
        self.source.mark_synced('codeforces')

    async def posts(self) -> int:
        """How many posts KCPC makes for the round: it ticks at the time."""
        await self.reminders.tick()
        return len(self.publisher.posts)


@pytest.fixture
async def kcpc() -> AsyncIterator[Kcpc]:
    db = await open_database(':memory:')
    kcpc = Kcpc(db)
    await kcpc.add_round()
    yield kcpc
    await db.close()


# KCPC's contest settings in a server, as admins may leave them.
KCPC_STATES = {
    'untouched': {},
    'enabled only': {'enabled': True},
    'no channel': {'enabled': True, 'platforms': ('codeforces',)},
    'disabled': {'channel_id': BOT_CHANNEL_ID},
    'not following codeforces': {
        'enabled': True,
        'channel_id': BOT_CHANNEL_ID,
        'platforms': ('atcoder', 'icpc'),
    },
    'set up': {'enabled': True, 'channel_id': BOT_CHANNEL_ID},
    'set up for codeforces alone': {
        'enabled': True,
        'channel_id': BOT_CHANNEL_ID,
        'platforms': ('codeforces',),
    },
    'set up with a role': {
        'enabled': True,
        'channel_id': BOT_CHANNEL_ID,
        'role_id': OTHER_ROLE_ID,
    },
    'no reminder times': {
        'enabled': True,
        'channel_id': BOT_CHANNEL_ID,
        'reminder_minutes': (),
    },
    'only a reminder time kcpc ignores': {
        'enabled': True,
        'channel_id': BOT_CHANNEL_ID,
        'reminder_minutes': (0,),
    },
}


@pytest.mark.parametrize('loaded', [True, False], ids=['loaded', 'not loaded'])
@pytest.mark.parametrize('state', list(KCPC_STATES))
async def test_a_codeforces_round_gets_one_post_whatever_kcpc_is_set_to(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
    state: str,
    loaded: bool,
) -> None:
    # KCPC's contests cog registers its source as it loads.
    if loaded:
        kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(GUILD_ID, CONTESTS, **KCPC_STATES[state])
    bot.kcpc = kcpc

    [reminder] = await plan_reminders(cog, user_db)
    await reminder
    tle_posts = reminder_channel.send.await_count
    kcpc_posts = await kcpc.posts()

    assert tle_posts + kcpc_posts == 1
    kcpc_covers = loaded and state.startswith('set up')
    assert kcpc_posts == kcpc_covers


async def test_tles_reminder_steps_back_for_kcpcs_start_post(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
) -> None:
    # KCPC with no reminder times but start posts on still posts the round,
    # at its start.
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID,
        CONTESTS,
        enabled=True,
        channel_id=BOT_CHANNEL_ID,
        reminder_minutes=(),
        start_posts=True,
    )
    bot.kcpc = kcpc

    [reminder] = await plan_reminders(cog, user_db)
    await reminder
    assert reminder_channel.send.await_count == 0
    assert await kcpc.posts() == 0

    await kcpc.clock.advance_to(kcpc.start)

    assert await kcpc.posts() == 1


async def test_a_round_gets_tles_post_where_kcpc_cannot_post(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
) -> None:
    # KCPC is set up, but its channel is gone, or the bot lacks a permission
    # there: one post rather than none.
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    kcpc.publisher.break_channel()
    bot.kcpc = kcpc

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    reminder_channel.send.assert_awaited_once()
    assert await kcpc.posts() == 0


async def test_without_kcpc_the_round_gets_tles_post(
    cog: Reminders,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
) -> None:
    # The bot has no KCPC: started with --nodb, every KCPC extension
    # disabled, or KCPC failed to start.
    [reminder] = await plan_reminders(cog, user_db)

    await reminder

    reminder_channel.send.assert_awaited_once()


async def test_tles_reminder_steps_back_with_a_note_in_the_log(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger='Reminders')
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    bot.kcpc = kcpc

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    reminder_channel.send.assert_not_awaited()
    assert logged(caplog)[-1][:2] == (
        logging.INFO,
        f'Contest reminder 1 hr before Codeforces Round {CONTEST_ID} in server '
        f"KCPC ({GUILD_ID}) not sent: KCPC's contest reminders post Codeforces "
        'rounds in this server.',
    )


async def test_tles_reminders_come_back_when_kcpc_stops_following_codeforces(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
) -> None:
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    bot.kcpc = kcpc
    reminder_clock.going.clear()
    [reminder] = await plan_reminders(cog, user_db)
    await asyncio.sleep(0)  # it waits for its time

    # KCPC's settings change after it was planned: TLE hears nothing of it,
    # and asks as the reminder is sent.
    await kcpc.guild_settings.update(GUILD_ID, CONTESTS, platforms=('atcoder',))
    reminder_clock.going.set()
    await reminder

    reminder_channel.send.assert_awaited_once()


async def test_tles_reminder_steps_back_when_kcpc_starts_following_codeforces(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    kcpc: Kcpc,
) -> None:
    kcpc.reminders.register(kcpc.source)
    bot.kcpc = kcpc
    reminder_clock.going.clear()
    [reminder] = await plan_reminders(cog, user_db)
    await asyncio.sleep(0)  # it waits for its time

    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    reminder_clock.going.set()
    await reminder

    reminder_channel.send.assert_not_awaited()


async def test_a_reminder_is_sent_when_asking_kcpc_fails(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    reminder_clock: FakeClock,
    reminder_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Two posts are better than none.
    settings = MagicMock()
    settings.get = AsyncMock(side_effect=RuntimeError('kcpc.db is locked'))
    bot.kcpc = SimpleNamespace(
        reminders=SimpleNamespace(features=[CONTESTS]),
        guild_settings=settings,
        publisher=SimpleNamespace(can_post=lambda guild_id, channel_id: True),
    )

    [reminder] = await plan_reminders(cog, user_db)
    await reminder

    reminder_channel.send.assert_awaited_once()
    [record] = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert record.getMessage() == (
        "Could not tell whether KCPC's contest reminders post Codeforces rounds "
        f'in server {GUILD_ID}, so its reminders are sent'
    )
    assert isinstance(record.exc_info[1], RuntimeError)  # type: ignore[index]


async def test_remind_settings_says_when_kcpc_posts_codeforces_rounds(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    reminder_channel: MagicMock,
    pings_role: discord.Role,
    kcpc: Kcpc,
) -> None:
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60])
    )
    bot.kcpc = kcpc
    before = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())
    await type(cog).settings.callback(cog, before)
    assert sent_embed(before).description == 'Current reminder settings'

    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())
    await type(cog).settings.callback(cog, ctx)

    assert sent_embed(ctx).description == (
        f'Current reminder settings\n\n{KCPC_REMINDS_TEXT}'
    )


async def test_remind_here_says_when_kcpc_posts_codeforces_rounds(
    cog: Reminders,
    bot: MagicMock,
    guild: MagicMock,
    pings_role: discord.Role,
    kcpc: Kcpc,
) -> None:
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    bot.kcpc = kcpc
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).here.callback(cog, ctx, pings_role, 60)

    assert sent_embed(ctx).description == (
        'Reminder settings saved. `/remind settings` shows them.\n\n'
        f'{KCPC_REMINDS_TEXT}'
    )


async def test_remind_on_says_when_kcpc_posts_codeforces_rounds(
    cog: Reminders,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    pings_role: discord.Role,
    kcpc: Kcpc,
) -> None:
    await user_db.reminders.set_reminder_settings(
        GUILD_ID, BOT_CHANNEL_ID, PINGS_ROLE_ID, json.dumps([60])
    )
    kcpc.reminders.register(kcpc.source)
    await kcpc.guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=BOT_CHANNEL_ID
    )
    bot.kcpc = kcpc
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    await type(cog).on.callback(cog, ctx)

    assert sent_embed(ctx).description == (
        f'Successfully subscribed to contest reminders\n\n{KCPC_REMINDS_ON_TEXT}'
    )
