"""Tests for TLE's RatedVc cog (tle.cogs.rated_vc): rated virtual contests.

Commands run by calling their callbacks, as discord.py does once it has parsed
the arguments, with a real in-memory user database (the ``user_db`` fixture)
and, where channels matter, a real access service. Discord itself (contexts,
the server, its channels and members) is mocked, but roles are real
``discord.Role`` objects. The rated virtual contest watcher runs one tick at a
time, on the test's clock, with Codeforces' submissions and the ranklist
cache's standings faked.
"""

import asyncio
import datetime as dt
import itertools
import logging
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.component.contests_common import (
    BOT_CHANNEL_ID,
    BOT_POSITION,
    BOT_ROLE_ID,
    CONTEST_ID,
    CONTEST_NAME,
    EVERYONE,
    GENERAL_ID,
    GUILD_ID,
    MEMBER_ID,
    OTHER_ID,
    STAFF_CHANNEL_ID,
    THIRD_ID,
    data_lines,
    from_a_command,
    make_change,
    make_channel,
    make_contest,
    make_ctx,
    make_member,
    make_role,
    make_thread,
    sent_embed,
    watermelon,
)
from tests.dbfaults import fails_cleanly_at_every_statement
from tle import constants
from tle.access.cog import RATED_VC_STAFF_WARNING, RATED_VC_WARNING
from tle.access.help import describe_cooldown
from tle.access.rules import Limit
from tle.access.service import AccessService
from tle.access.settings import GuildAccess
from tle.cogs import rated_vc
from tle.cogs.rated_vc import (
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
    UNSCORABLE_RATED_VC_TEXT,
    VC_RANKLIST_NOTE,
    RatedVc,
    RatedVcLeaveView,
    _SignUp,
)
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    graph_common as gc,
    tasks,
)
from tle.util.codeforces_api import (
    Member,
    Party,
    ProblemResult,
    RanklistRow,
    RatingChange,
    Submission,
)
from tle.util.db.user_db_conn import ResultsPost, UserDbConn
from tle.util.discord_common import NOT_IN_A_THREAD_MESSAGE
from tle.util.ranklist import Ranklist, virtual
from tle.util.standings import ContestCogError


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
def bot(user_db: UserDbConn) -> MagicMock:
    """TLE's bot, without an access service until a test gives it one."""
    bot = MagicMock(spec=commands.Bot)
    bot.user_db = user_db
    bot.cf_cache = MagicMock()
    return bot


@pytest.fixture
async def cog(bot: MagicMock) -> AsyncIterator[RatedVc]:
    cog = RatedVc(bot)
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


# The access rules decide


def test_the_access_rules_alone_decide_who_may_use_each_command(
    cog: RatedVc,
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


def test_heavy_commands_have_cooldowns(cog: RatedVc) -> None:
    cooldowns = {
        command.qualified_name: describe_cooldown(command)
        for command in cog.walk_commands()
        if command.cooldown is not None
    }

    assert cooldowns == {
        'ratedvc': 'Once every minute for each member',
        'vcrating': 'Once every 20 seconds for each member',
    }


# Ready and unloaded


async def test_once_ready_it_watches_the_rated_virtual_contests(cog: RatedVc) -> None:
    await cog.on_ready()
    await cog.on_ready()  # after a reconnect: still the one watcher

    assert cog._watch_rated_vcs_task.running


async def test_unloaded_it_stops_watching(cog: RatedVc) -> None:
    await cog.on_ready()

    await cog.cog_unload()

    assert not cog._watch_rated_vcs_task.running


async def test_unloaded_it_closes_the_open_sign_ups(
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)

    await cog.cog_unload()

    # A Join pressed on the old message is refused, without asking Codeforces.
    assert await join(cog, signup, alice) == RATED_VC_CLOSED_TEXT
    visited.assert_not_awaited()
    assert cog._signups == {}


async def test_it_loads_without_tles_caches(bot: MagicMock) -> None:
    # As in the boot tests, which leave TLE's caches out.
    del bot.cf_cache
    cog = RatedVc(bot)

    await cog.cog_load()

    assert cog._signups == {}
    await cog.cog_unload()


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
    cog: RatedVc,
    user_db: UserDbConn,
    guild: MagicMock,
    access: AccessService,
    place: int,
    warning: str | None,
) -> None:
    channel = make_channel(place)
    ctx = make_ctx(guild, channel, make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    assert await user_db.rated_vcs.get_rated_vc_channel(GUILD_ID) == place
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
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_rated_vc_channel(GUILD_ID) is None
    ctx.send.assert_not_awaited()


async def test_without_bot_channels_set_ratedvc_channel_warns(
    cog: RatedVc, bot: MagicMock, guild: MagicMock
) -> None:
    bot.access = AccessService(bot)  # a server whose access settings are unset
    channel = make_channel(GENERAL_ID)
    ctx = make_ctx(guild, channel, make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    warning = RATED_VC_WARNING.format(channel=channel.mention)
    assert sent_embed(ctx).description == f'{RATED_VC_CHANNEL_SET_TEXT}\n\n{warning}'


async def test_without_an_access_service_set_ratedvc_channel_never_warns(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock
) -> None:
    ctx = make_ctx(guild, make_channel(GENERAL_ID), make_member())

    await type(cog).set_ratedvc_channel.callback(cog, ctx)

    assert await user_db.rated_vcs.get_rated_vc_channel(GUILD_ID) == GENERAL_ID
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
    cog: RatedVc,
    user_db: UserDbConn,
    guild: MagicMock,
    rated_vc_channel: int | None,
    text: str,
) -> None:
    if rated_vc_channel is not None:
        await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, rated_vc_channel)
    ctx = make_ctx(guild, make_channel(STAFF_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    assert str(refused.value) == text
    # Codeforces wasn't asked anything, so the member's cooldown isn't spent.
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_ratedvc_refused_after_asking_codeforces_spends_its_cooldown(
    cog: RatedVc,
    bot: MagicMock,
    user_db: UserDbConn,
    guild: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot.cf_cache.contest_cache.get_contest.return_value = make_contest('FINISHED')
    # Too few contestants were rated.
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=[]))
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    with pytest.raises(ContestCogError, match="can't be a rated virtual contest"):
        await type(cog).ratedvc.callback(cog, ctx, CONTEST_ID)

    ctx.command.reset_cooldown.assert_not_called()
    assert cog._signups == {}


async def test_ratedvc_refuses_a_contest_it_cannot_score_before_asking_codeforces(
    cog: RatedVc,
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
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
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
        await user_db.handles.set_handle(member_id, GUILD_ID, handle)
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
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
    cog: RatedVc, guild: MagicMock, author: MagicMock | None = None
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


async def join(cog: RatedVc, signup: _SignUp, member: MagicMock) -> str:
    """Press Join as ``member``; the answer."""
    assert signup.view is not None
    interaction = make_press(cog.bot, member)
    await signup.view.join_button.callback(interaction)
    return answer(interaction)


async def leave(cog: RatedVc, signup: _SignUp, member: MagicMock) -> str:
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
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []


async def test_ratedvc_posts_a_sign_up_with_nobody_in_it(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    visited.assert_not_awaited()
    ctx.command.reset_cooldown.assert_not_called()


async def test_a_server_has_one_sign_up_open_at_a_time(
    cog: RatedVc,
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
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID + 1, BOT_CHANNEL_ID)
    other, _ = await open_signup(cog, other_guild)
    assert cog._signups == {GUILD_ID: signup, GUILD_ID + 1: other}


async def test_a_sign_up_opened_while_codeforces_was_asked_is_the_only_one(
    cog: RatedVc,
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
    cog: RatedVc,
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
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)

    assert await join(cog, signup, alice) == RATED_VC_JOINED_TEXT
    visited.assert_awaited_once()


async def test_a_full_sign_up_refuses_a_join_stating_the_limit(
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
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
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    signup.joined.update({member_id: f'h{member_id}' for member_id in range(24)})

    answers = await asyncio.gather(join(cog, signup, alice), join(cog, signup, bob))

    assert sorted(text.startswith('You joined') for text in answers) == [False, True]
    assert RATED_VC_FULL_TEXT.format(limit=25) in answers
    assert len(signup.joined) == 25


async def test_join_without_a_handle_is_refused(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    dave = findable_member(guild, THIRD_ID + 1, 'dave')
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, dave) == RATED_VC_NO_HANDLE_TEXT
    visited.assert_not_awaited()
    assert signup.joined == {}
    assert signup.checking == set()  # the place is free again


async def test_join_by_a_member_in_a_rated_virtual_contest_is_refused(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    # In another server's contest: a member is in one at most, anywhere.
    await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID]
    )
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, alice) == RATED_VC_BUSY_TEXT
    visited.assert_not_awaited()
    assert signup.joined == {}


async def test_join_by_a_member_who_submitted_is_refused_and_remembered(
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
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
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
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
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    other_guild = MagicMock(spec=discord.Guild, id=GUILD_ID + 1)
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID + 1, BOT_CHANNEL_ID)
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID + 1, 'alice')
    elsewhere, _ = await open_signup(cog, other_guild)
    await join(cog, elsewhere, alice)
    signup, _ = await open_signup(cog, guild)

    assert await join(cog, signup, alice) == RATED_VC_OTHER_SIGNUP_TEXT
    assert signup.joined == {}
    assert elsewhere.joined == {MEMBER_ID: 'alice'}


async def test_join_after_the_start_is_refused(
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await cog._start_rated_vc(signup)

    assert await join(cog, signup, bob) == RATED_VC_CLOSED_TEXT
    assert signup.joined == {MEMBER_ID: 'alice'}


async def test_a_join_checked_while_the_sign_up_closes_is_refused(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []


async def test_join_switched_off_is_refused_privately_before_anything(
    cog: RatedVc,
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
    cog: RatedVc,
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
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)

    assert await leave(cog, signup, bob) == RATED_VC_NOT_JOINED_TEXT
    assert await leave(cog, signup, alice) == RATED_VC_LEFT_SIGNUP_TEXT
    assert signup.joined == {}
    assert joined_field(shown(signup)) == ('Joined (0/25)', 'Nobody yet.')


async def test_the_contest_starts_for_exactly_those_who_joined(
    cog: RatedVc,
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

    [vc_id] = await user_db.rated_vcs.get_ongoing_rated_vc_ids()
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [
        MEMBER_ID,
        OTHER_ID,
    ]
    vc = await user_db.rated_vcs.get_rated_vc(vc_id)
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
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    assert signup.message is not None
    stored_by_then: list[list[int]] = []

    async def edit(**kwargs: Any) -> None:
        stored_by_then.append(await user_db.rated_vcs.get_ongoing_rated_vc_ids())

    signup.message.edit.side_effect = edit

    await cog._start_rated_vc(signup)

    # ;ratedvc leave finds the contest whenever the sign-up looks closed.
    [[vc_id]] = stored_by_then
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]


async def test_a_closed_sign_up_is_never_shown_open_again(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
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
    while not await user_db.rated_vcs.get_ongoing_rated_vc_ids():
        await asyncio.sleep(0.01)
    for _ in range(20):  # the start goes on to show the sign-up closed
        await asyncio.sleep(0)
    released.set()
    await asyncio.gather(refresh, start)
    await cog.refresh_signup(signup)  # after the close: nothing

    # The closed sign-up is what was shown last.
    assert landed_open == [True, False]


async def test_a_sign_up_nobody_joined_starts_nothing(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    signup, _ = await open_signup(cog, guild)

    await cog._start_rated_vc(signup)

    signup.channel.send.assert_awaited_once()
    assert signup.channel.send.await_args.kwargs['embed'].description == (
        RATED_VC_NOBODY_TEXT.format(name=f'`{CONTEST_NAME}`')
    )
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert cog._signups == {}


async def test_a_member_in_a_contest_by_the_start_is_left_out_and_named(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, bob, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    await join(cog, signup, bob)
    elsewhere = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [OTHER_ID]
    )

    await cog._start_rated_vc(signup)

    ongoing = await user_db.rated_vcs.get_ongoing_rated_vc_ids()
    [vc_id] = [vc_id for vc_id in ongoing if vc_id != elsewhere]
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]
    starting, alert = signup.channel.send.await_args_list
    assert starting.kwargs['embed'].description == (
        f'[alice]({cf.PROFILE_BASE_URL}alice)\n\nLeft out, as they are in another '
        f'rated virtual contest: <@{OTHER_ID}>'
    )
    assert alert.args == (f'<@{MEMBER_ID}>',)


async def test_a_sign_up_whose_members_are_all_busy_starts_nothing(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    elsewhere = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID]
    )

    await cog._start_rated_vc(signup)

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [elsewhere]
    signup.channel.send.assert_awaited_once()
    assert signup.channel.send.await_args.kwargs['embed'].description == (
        RATED_VC_ALL_BUSY_TEXT.format(name=f'`{CONTEST_NAME}`')
    )


async def test_the_contest_starts_once_the_sign_up_time_has_passed(
    cog: RatedVc,
    user_db: UserDbConn,
    guild: MagicMock,
    visited: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rated_vc, '_RATED_VC_SIGNUP_TIME', 0)
    signup, _ = await open_signup(cog, guild)
    # Its task hasn't run yet: Alice joins before the time has passed.
    signup.joined[MEMBER_ID] = 'alice'
    assert signup.task is not None

    await asyncio.wait_for(signup.task, 5)

    [vc_id] = await user_db.rated_vcs.get_ongoing_rated_vc_ids()
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]
    assert cog._signups == {}


async def test_unloading_the_cog_drops_its_sign_ups(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, visited: AsyncMock
) -> None:
    alice, _, _ = people(guild)
    signup, _ = await open_signup(cog, guild)
    await join(cog, signup, alice)
    assert signup.task is not None

    await cog.cog_unload()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(signup.task, 5)
    assert cog._signups == {}
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert signup.view is not None
    assert signup.view.is_finished()


async def press_leave(cog: RatedVc, vc_id: int, member: MagicMock) -> str:
    """Press the Leave under the start of the contest ``vc_id``; the answer."""
    view = RatedVcLeaveView(cog, vc_id, finish_time=VC_FINISH)
    interaction = make_press(cog.bot, member)
    await view.leave_button.callback(interaction)
    return answer(interaction)


async def test_leave_under_the_start_takes_the_member_out_of_that_contest(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, carol = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    other = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID, [THIRD_ID]
    )

    assert await press_leave(cog, other, alice) == RATED_VC_NOT_IN_TEXT
    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [OTHER_ID]
    assert await user_db.rated_vcs.get_rated_vc_user_ids(other) == [THIRD_ID]
    assert sorted(await user_db.rated_vcs.get_ongoing_rated_vc_ids()) == sorted(
        [vc_id, other]
    )
    assert await press_leave(cog, vc_id, carol) == RATED_VC_NOT_IN_TEXT


async def test_the_leave_under_the_start_switched_off_is_refused_privately(
    cog: RatedVc,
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

    assert MEMBER_ID in await user_db.rated_vcs.get_rated_vc_user_ids(vc_id)


async def test_the_last_member_to_leave_ends_the_contest(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})

    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []


@pytest.mark.parametrize('how', ['time is up', 'finished'])
async def test_leave_after_the_end_says_the_contest_has_ended(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, clock: 'Clock', how: str
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    if how == 'time is up':
        clock.now = VC_FINISH
    else:
        await user_db.rated_vcs.finish_rated_vc(vc_id)

    assert await press_leave(cog, vc_id, alice) == RATED_VC_ENDED_TEXT
    assert MEMBER_ID in await user_db.rated_vcs.get_rated_vc_user_ids(vc_id)


async def test_a_press_does_not_put_off_the_end_of_the_leave_under_the_start(
    cog: RatedVc, guild: MagicMock, clock: 'Clock'
) -> None:
    view = RatedVcLeaveView(cog, 1, finish_time=VC_FINISH)
    assert view.timeout == 130 * 60
    clock.now = VC_START + 100 * 60

    # discord.py restarts the timeout from this after the check.
    assert await view.interaction_check(make_press(cog.bot, make_member())) is True

    assert view.timeout == 30 * 60


async def test_the_leave_under_the_start_is_disabled_when_the_contest_ends(
    cog: RatedVc,
) -> None:
    view = RatedVcLeaveView(cog, 1, finish_time=0.0)
    view.message = MagicMock(spec=discord.Message)
    cog.leave_views.add(view)

    await view.on_timeout()

    assert all(item.disabled for item in view.children)
    view.message.edit.assert_awaited_once_with(view=view)
    assert cog.leave_views == set()


async def test_ratedvc_leave_takes_the_member_out_of_the_sign_up(
    cog: RatedVc, guild: MagicMock, visited: AsyncMock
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
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice', OTHER_ID: 'bob'})
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    await type(cog).ratedvc_leave.callback(cog, ctx)

    assert sent_embed(ctx).description == RATED_VC_LEFT_TEXT
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [OTHER_ID]


async def test_ratedvc_leave_with_nothing_to_leave_says_so(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock, clock: 'Clock'
) -> None:
    alice, _, _ = people(guild)
    # Another server's contest is its own.
    elsewhere = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID + 1, [MEMBER_ID]
    )
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)

    with pytest.raises(ContestCogError) as refused:
        await type(cog).ratedvc_leave.callback(cog, ctx)

    assert str(refused.value) == RATED_VC_NOTHING_TO_LEAVE_TEXT
    assert await user_db.rated_vcs.get_rated_vc_user_ids(elsewhere) == [MEMBER_ID]


def test_ratedvc_help_states_the_limit_and_the_times(cog: RatedVc) -> None:
    help_text = ' '.join(str(type(cog).ratedvc.help).split())

    assert 'at most 25,' in help_text
    assert 'After 5 minutes it starts' in help_text
    assert 'plus 10 minutes to start it' in help_text


async def test_unregistervc_takes_a_member_out_of_their_ongoing_contest_only(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock
) -> None:
    alice = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)
    old = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID, [MEMBER_ID]
    )
    await user_db.rated_vcs.record_rated_vc_results(old, {MEMBER_ID: 100})

    with pytest.raises(ContestCogError) as refused:
        await type(cog)._unregistervc.callback(cog, ctx, alice)
    assert str(refused.value) == (
        f"<@{MEMBER_ID}> isn't in a rated virtual contest of this server."
    )

    new = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 2.0, 3.0, GUILD_ID, [MEMBER_ID]
    )
    await type(cog)._unregistervc.callback(cog, ctx, alice)

    assert await user_db.rated_vcs.get_rated_vc_user_ids(new) == []
    # The finished contest's rating stays.
    assert await vc_rating(user_db, MEMBER_ID) == 1600


async def test_unregistervc_leaves_another_servers_contest_alone(
    cog: RatedVc, user_db: UserDbConn, guild: MagicMock
) -> None:
    alice = make_member()
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), alice)
    elsewhere = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID + 1, [MEMBER_ID]
    )

    with pytest.raises(ContestCogError) as refused:
        await type(cog)._unregistervc.callback(cog, ctx, alice)

    assert str(refused.value) == (
        f"<@{MEMBER_ID}> isn't in a rated virtual contest of this server."
    )
    assert await user_db.rated_vcs.get_rated_vc_user_ids(elsewhere) == [MEMBER_ID]


@pytest.fixture
async def rated(user_db: UserDbConn) -> None:
    """Alice, whose handle is tourist, finished a rated virtual contest with
    a rating of 1600.
    """
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'tourist')
    vc_id = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 0.0, 1.0, GUILD_ID, [MEMBER_ID]
    )
    await user_db.rated_vcs.update_vc_rating(vc_id, MEMBER_ID, 1600)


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
    cog: RatedVc, guild: MagicMock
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
    cog: RatedVc,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bob left while the bot was down: his handle is still marked active.
    vc_id = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, 2.0, 3.0, GUILD_ID, [OTHER_ID]
    )
    await user_db.handles.set_handle(OTHER_ID, GUILD_ID, 'petr')
    await user_db.rated_vcs.record_rated_vc_results(vc_id, {OTHER_ID: 40})
    ctx = make_ctx(guild, make_channel(BOT_CHANNEL_ID), make_member())

    async def find(ctx: Any, argument: str) -> MagicMock:
        if int(argument) == OTHER_ID:
            raise commands.MemberNotFound(argument)
        return make_member()

    cog.member_converter = MagicMock(convert=AsyncMock(side_effect=find))
    pages: list[Any] = []

    async def paginate(channel: Any, given: list[Any], **kwargs: Any) -> None:
        pages.extend(given)

    monkeypatch.setattr(rated_vc.paginator, 'paginate', paginate)

    await type(cog).vcratings.callback(cog, ctx)

    # Alice alone, rather than a failure.
    [(_, embed)] = pages
    assert 'tourist' in embed.description
    assert 'petr' not in embed.description


@pytest.mark.usefixtures('rated')
async def test_vcratings_lists_the_rated_members_in_one_query(
    cog: RatedVc, guild: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.handles.set_handle(OTHER_ID, GUILD_ID, 'petr')  # linked, never rated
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
    cog: RatedVc,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for finish, rating in ((2.0, 1300), (3.0, 1350)):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            CONTEST_ID, 0.0, finish, GUILD_ID, [OTHER_ID]
        )
        await user_db.rated_vcs.update_vc_rating(vc_id, OTHER_ID, rating)
        await user_db.rated_vcs.finish_rated_vc(vc_id)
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
    cog: RatedVc, guild: MagicMock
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
    monkeypatch.setattr(rated_vc, 'time', SimpleNamespace(time=clock))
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
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    for member_id, handle in handles.items():
        if handle is not None:
            await user_db.handles.set_handle(member_id, GUILD_ID, handle)
    vc_id = await user_db.rated_vcs.create_rated_vc(
        CONTEST_ID, VC_START, VC_FINISH, GUILD_ID, list(handles)
    )
    assert vc_id is not None
    return vc_id


async def tick(cog: RatedVc) -> None:
    """Run the rated virtual contest watcher once, as its task does every 5
    minutes.
    """
    task = cog._watch_rated_vcs_task
    assert isinstance(task, tasks.Task)
    await task.func(cog, None)


async def vc_rating(user_db: UserDbConn, member_id: int) -> int | None:
    return await user_db.rated_vcs.get_vc_rating(member_id, default_if_not_exist=False)


def logged(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str, bool]]:
    """What the cog logged: each record's level, text and whether it has a
    traceback.
    """
    return [
        (record.levelno, record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == 'RatedVc'
    ]


async def test_while_a_rated_virtual_contest_runs_its_standings_are_posted(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).standings_message_id == message.id
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]


async def test_at_its_end_a_rated_virtual_contest_saves_and_posts_the_ratings(
    cog: RatedVc,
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

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    # Those who took no part leave it, so that it doesn't rate them.
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]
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
    vc = await user_db.rated_vcs.get_rated_vc(vc_id)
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
    cog: RatedVc,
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
    caplog.set_level(logging.INFO, logger='RatedVc')

    await tick(cog)

    assert sorted(submissions.requests) == ['alice', 'renamed']
    [(level, text, traceback)] = logged(caplog)
    assert (level, traceback) == (logging.INFO, False)
    assert text.startswith(f'Rated virtual contest {vc_id}: renamed took no part.')
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_a_submission_still_being_judged_keeps_the_contest_open(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]
    assert await vc_rating(user_db, MEMBER_ID) is None


async def test_submissions_after_its_end_count_for_nothing(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1525


async def test_a_member_may_start_up_to_10_minutes_before_it(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]


async def test_a_contest_that_ends_while_its_submissions_come_waits_a_tick(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]

    await tick(cog)
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_a_finish_tried_again_after_a_failure_changes_each_rating_once(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]
    # Nothing of the failed finish stays.
    assert await vc_rating(user_db, MEMBER_ID) is None
    assert await vc_rating(user_db, OTHER_ID) is None
    await tick(cog)

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert await vc_rating(user_db, OTHER_ID) == 1470


async def test_a_contest_whose_channel_is_gone_finishes_an_hour_late_unposted(
    cog: RatedVc,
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
    caplog.set_level(logging.INFO, logger='RatedVc')

    # It waits for its channel, without asking Codeforces anything.
    clock.now = VC_FINISH + 59 * 60
    await tick(cog)
    assert submissions.requests == []
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]

    clock.now = VC_FINISH + 61 * 60
    await tick(cog)

    # Its members' handles come from its server.
    assert sorted(submissions.requests) == ['alice', 'bob']
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [MEMBER_ID]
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
    cog: RatedVc,
    user_db: UserDbConn,
    clock: Clock,
    submissions: Submissions,
    vc_standings: VcStandings,
    vc_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    submissions.errors['alice'] = cf.ClientError()
    caplog.set_level(logging.INFO, logger='RatedVc')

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
    cog: RatedVc,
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
    caplog.set_level(logging.WARNING, logger='RatedVc')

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
    cog: RatedVc,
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
    caplog.set_level(logging.INFO, logger='RatedVc')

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
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).standings_message_id == message.id


async def test_a_deleted_standings_message_is_posted_again(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).standings_message_id == second.id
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
    cog: RatedVc,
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
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE
    if count >= 25:
        assert len(results) > 1


async def test_the_final_standings_are_shown_before_the_ratings_are_saved(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def restart(bot: MagicMock) -> RatedVc:
    """The cog as a restart loads it, on the same user.db."""
    return RatedVc(bot)


async def test_a_failed_results_post_is_tried_again_after_a_restart(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.STARTED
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE
    await tick(cog)
    assert len(results_of(vc_channel.fake.messages)) == 1


async def test_a_part_already_posted_is_never_posted_again(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_results_wait_while_the_channel_cannot_be_read(
    cog: RatedVc,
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
    caplog.set_level(logging.WARNING, logger='RatedVc')

    await tick(cog)
    await tick(cog)

    # Nothing is resent unseen, and it is said once.
    assert results_of(vc_channel.fake.messages) == []
    [(level, text, _)] = logged(caplog)
    assert level == logging.WARNING
    assert text.startswith(
        f"The results of rated virtual contest {vc_id} aren't posted again until"
    )
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.STARTED

    vc_channel.fake.history_error = None
    await tick(cog)

    assert len(results_of(vc_channel.fake.messages)) == 1
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_results_all_posted_before_a_crash_are_only_marked_done(
    cog: RatedVc,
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
    mark = user_db.rated_vcs.set_rated_vc_results_post

    async def stops(vc_id: int, state: ResultsPost) -> None:
        raise RuntimeError('stopped')

    monkeypatch.setattr(user_db.rated_vcs, 'set_rated_vc_results_post', stops)
    await tick(cog)
    monkeypatch.setattr(user_db.rated_vcs, 'set_rated_vc_results_post', mark)
    assert len(results_of(vc_channel.fake.messages)) == 1
    sent_before = vc_channel.send.await_count

    await tick(await restart(bot))

    assert vc_channel.send.await_count == sent_before
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_results_not_started_are_posted_without_reading_the_channel(
    cog: RatedVc,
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
    await user_db.rated_vcs.record_rated_vc_results(vc_id, {MEMBER_ID: 40}, post=True)

    await tick(await restart(bot))

    assert len(results_of(vc_channel.fake.messages)) == 1
    assert vc_channel.fake.reads == []
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_a_post_that_fails_as_the_contest_ends_is_tried_on_the_next_tick(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_a_contest_its_members_all_left_posts_no_results(
    cog: RatedVc,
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_results_left_unposted_for_an_hour_are_warned_of_once(
    cog: RatedVc,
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
    caplog.set_level(logging.WARNING, logger='RatedVc')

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
    cog: RatedVc, clock: Clock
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


def test_rated_standings_pages_hold_15_rows_longer_than_a_message(
    cog: RatedVc, clock: Clock
) -> None:
    # An embed holds 4096 characters, so its pages stay as they were: they
    # need not fit the 2000 of a message's text, as ;ranklist's do.
    handles = [f'member{number:02}'.ljust(24, 'x') for number in range(15)]
    contest = make_contest('FINISHED')
    problems = [
        watermelon(contest)._replace(index=chr(ord('A') + number))
        for number in range(26)
    ]
    solved = ProblemResult(
        points=4500.0,
        penalty=None,
        rejectedAttemptCount=0,
        type='FINAL',
        bestSubmissionTimeSeconds=600,
    )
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
            points=45000.0,
            penalty=0,
            problemResults=[solved] * len(problems),
        )
        for rank, handle in enumerate(handles, start=1)
    ]
    ranklist = Ranklist(contest, problems, rows, 0.0, is_rated=False)
    vc = SimpleNamespace(id=1, start_time=VC_START, finish_time=VC_FINISH)

    heading, page = cog._make_vc_standings_embeds(
        vc, ranklist, handles, now=VC_START, judging=False, final=False
    )

    assert 2000 < len(page.description or '') <= 4096
    assert len(data_lines(str(page.description))) == 15


def test_the_note_on_cut_standings_counts_the_rows_of_pages_of_any_size(
    cog: RatedVc, clock: Clock
) -> None:
    # 60 problems solved: fewer than 15 rows fit an embed, which the note
    # took each page to hold.
    handles = [f'member_{number:03}_with_a_long_name' for number in range(200)]
    contest = make_contest('FINISHED')
    problems = [
        watermelon(contest)._replace(index=f'P{number}') for number in range(60)
    ]
    solved = ProblemResult(
        points=4500.0,
        penalty=None,
        rejectedAttemptCount=0,
        type='FINAL',
        bestSubmissionTimeSeconds=600,
    )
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
            points=45000.0,
            penalty=0,
            problemResults=[solved] * len(problems),
        )
        for rank, handle in enumerate(handles, start=1)
    ]
    ranklist = Ranklist(contest, problems, rows, 0.0, is_rated=False)
    vc = SimpleNamespace(id=1, start_time=VC_START, finish_time=VC_FINISH)

    embeds = cog._make_vc_standings_embeds(
        vc, ranklist, handles, now=VC_START, judging=False, final=False
    )

    pages = [data_lines(str(embed.description)) for embed in embeds[1:]]
    assert all(len(embed.description or '') <= 4096 for embed in embeds[1:])
    assert all(len(page) < 15 for page in pages)
    shown = sum(map(len, pages))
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
    cog: RatedVc,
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
    cog: RatedVc,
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
    await user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, GENERAL_ID)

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
    cog: RatedVc,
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
    mark = user_db.rated_vcs.set_rated_vc_results_post

    async def stops(vc_id: int, state: ResultsPost) -> None:
        raise RuntimeError('stopped')

    monkeypatch.setattr(user_db.rated_vcs, 'set_rated_vc_results_post', stops)
    await tick(cog)
    monkeypatch.setattr(user_db.rated_vcs, 'set_rated_vc_results_post', mark)
    # A busy channel since.
    vc_channel.fake.messages += [
        posted_message([discord.Embed(description='chat')], author_id=MEMBER_ID)
        for _ in range(1500)
    ]
    sent_before = vc_channel.send.await_count
    caplog.set_level(logging.WARNING, logger='RatedVc')
    caplog.clear()

    await tick(await restart(bot))

    # Found among the first messages read: nothing is given up.
    assert logged(caplog) == []
    assert vc_channel.send.await_count == sent_before
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_a_retry_gives_up_when_too_many_messages_came_since(
    cog: RatedVc,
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
    caplog.set_level(logging.WARNING, logger='RatedVc')

    await tick(await restart(bot))

    # It can't tell, so it sends nothing, says so, and stops trying.
    assert results_of(vc_channel.fake.messages) == []
    [(level, text, _)] = logged(caplog)
    assert level == logging.WARNING
    assert text.startswith(f'The results of rated virtual contest {vc_id} are given up')
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_a_leave_after_the_first_standings_still_rates_what_was_sent_by_then(
    cog: RatedVc,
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
    assert sorted(await user_db.rated_vcs.get_rated_vc_user_ids(vc_id)) == sorted(
        [MEMBER_ID, OTHER_ID]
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
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [OTHER_ID]
    assert await vc_rating(user_db, OTHER_ID) == 1530


async def test_a_contest_everyone_left_late_finishes_and_rates_them(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]

    # The next watch finishes it, long before its end.
    clock.now = VC_START + 40 * 60
    await tick(cog)

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1470
    assert await vc_rating(user_db, OTHER_ID) == 1530
    first, results = vc_channel.fake.messages
    assert first.id == standings.id
    edited, final = vc_channel.fake.edits[-1]
    assert edited == standings.id
    assert final[0].author.name == 'Final standings'
    assert results_of([results]) == [results]


async def test_a_contest_everyone_left_late_ends_when_they_left_for_its_results(
    cog: RatedVc,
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
    other = await user_db.rated_vcs.create_rated_vc(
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
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).finish_time == VC_START + 40 * 60
    assert (await user_db.rated_vcs.get_rated_vc(other)).finish_time == VC_FINISH
    await user_db.rated_vcs.set_rated_vc_results_post(vc_id, ResultsPost.STARTED)
    clock.now = VC_START + 45 * 60
    await tick(cog)

    assert vc_channel.fake.reads == [
        dt.datetime.fromtimestamp(VC_START + 30 * 60, dt.timezone.utc)
    ]
    assert len(results_of(vc_channel.fake.messages)) == 1
    assert (
        await user_db.rated_vcs.get_rated_vc(vc_id)
    ).results_post == ResultsPost.DONE


async def test_a_contest_everyone_left_late_waits_for_its_judging(
    cog: RatedVc,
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
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]
    assert await vc_rating(user_db, MEMBER_ID) is None

    submissions.by_handle['alice'] = [virtual_submission('alice', 10)]
    clock.now = VC_START + 45 * 60
    await tick(cog)

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []
    assert await vc_rating(user_db, MEMBER_ID) == 1540


async def test_standings_posted_while_the_last_member_left_freely_are_removed(
    cog: RatedVc,
    user_db: UserDbConn,
    guild: MagicMock,
    clock: Clock,
    vc_channel: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice, _, _ = people(guild)
    vc_id = await start_vc(user_db, {MEMBER_ID: 'alice'})
    leave = user_db.rated_vcs.leave_rated_vc

    async def leave_as_a_watch_posts_standings(*args: Any, **kwargs: Any) -> Any:
        left = await leave(*args, **kwargs)
        await user_db.rated_vcs.set_rated_vc_standings_message(vc_id, 777)
        return left

    monkeypatch.setattr(
        user_db.rated_vcs, 'leave_rated_vc', leave_as_a_watch_posts_standings
    )

    assert await press_leave(cog, vc_id, alice) == RATED_VC_LEFT_TEXT

    assert vc_channel.fake.removed == [777]
    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []


async def test_a_contest_staff_emptied_waits_for_its_end(
    cog: RatedVc,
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

    assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]
    assert (await user_db.rated_vcs.get_rated_vc(vc_id)).finish_time == VC_FINISH


async def test_ratedvc_leave_after_the_first_standings_says_it_still_rates(
    cog: RatedVc,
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
    assert MEMBER_ID in await user_db.rated_vcs.get_rated_vc_user_ids(vc_id)
    with pytest.raises(ContestCogError, match='left this rated virtual contest'):
        await type(cog).ratedvc_leave.callback(cog, ctx)


async def test_the_results_mention_the_rank_role_the_server_chose(
    cog: RatedVc, bot: MagicMock, user_db: UserDbConn, guild: MagicMock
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
            user_id=MEMBER_ID, handle='alice', old_rating=None, new_rating=1700
        )
    ]

    [[embed]] = await cog._make_vc_results_parts(vc, guild, rows)

    rank_changes = str(embed.fields[0].value)
    assert chosen.mention in rank_changes
    assert first.mention not in rank_changes


# Work a command starts but doesn't wait for waits for Codeforces as
# background work does, however long the queue


async def test_a_sign_up_started_by_ratedvc_waits_as_background_work(
    cog: RatedVc,
    guild: MagicMock,
    visited: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rated_vc, '_RATED_VC_SIGNUP_TIME', 0)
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
