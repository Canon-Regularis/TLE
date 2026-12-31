"""Tests for TLE's Handles cog: its commands' replies, and how they behave.

The access rules alone decide who may use each command, so the cog has no
checks of its own. Slow commands answer within Discord's 3 seconds by typing
first. Mistyped choices get the choices, the self-service ping roles are
checked before they are handed out, and replies never name a role or an id.
A member who joins while Codeforces fails is only logged. A rank update
updates every member it can, logs each it can't, and posts the rank changes
all the same; one server's failure stops no other.

The cog reads and writes a real in-memory user database (the ``user_db``
fixture). Discord is mocked, and Codeforces is patched, so no test reaches
either. Commands run as their callbacks, as in the other cog tests, or through
a real bot where discord.py's own argument parsing or error handling matters.
"""

import asyncio
import contextlib
import datetime as dt
import logging
from collections.abc import AsyncIterator, Callable
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from tests.dbfaults import fails_cleanly_at_every_statement
from tle import constants
from tle.access.rules import Asker
from tle.access.service import AccessService
from tle.access.settings import GuildAccess
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    events,
    oauth,
)
from tle.util.cache import ContestNotFound
from tle.util.db.user_db_conn import DummyUserDbConn, Referral, UserDbConn
from tle.util.discord_common import NOT_IN_A_THREAD_MESSAGE

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
MEMBER_ID = 1_200_000_000_000_000_001
OTHER_MEMBER_ID = 1_200_000_000_000_000_002
THIRD_MEMBER_ID = 1_200_000_000_000_000_003
CHANNEL_ID = 1_300_000_000_000_000_001
STAFF_CHANNEL_ID = 1_300_000_000_000_000_009
PING_ROLE_ID = 1_400_000_000_000_000_001
TRUSTED_ROLE_ID = 1_400_000_000_000_000_002
PURGATORY_ROLE_ID = 1_400_000_000_000_000_003
EXPERT_ROLE_ID = 1_400_000_000_000_000_004
BOT_ROLE_ID = 1_400_000_000_000_000_009
HANDLE = 'Fake_Coder'  # a made-up account
SHOWN_HANDLE = r'Fake\_Coder'  # as Discord's markdown needs it
CONTEST_ID = 1950
# The bot's highest role is at this position.
BOT_POSITION = 10
EVERYONE = discord.Permissions(
    view_channel=True, send_messages=True, read_message_history=True
)
NO_TRUSTED_ROLE = 'This server has no trusted role, so nobody can be made trusted.'
TRUSTED_ROLE_REFUSED = (
    "I can't give the trusted role: it must be below my highest role, and I need "
    'the Manage Roles permission.'
)


@pytest.fixture
def handles() -> ModuleType:
    """tle.cogs.handles, which draws with cairo and Pango through gi.

    Docker and CI have them; a bare virtualenv may not, so these tests skip there.
    """
    pytest.importorskip('gi')
    from tle.cogs import handles

    return handles


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by their default names, whatever the environment says."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_PURGATORY', 'Purgatory')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


def codeforces_user(handle: str = HANDLE, rating: int | None = None) -> cf.User:
    """A made-up account, as cf.user.info returns it; unrated by default, so
    linking it needs no rank role.
    """
    return cf.User(
        handle=handle,
        firstName=None,
        lastName=None,
        country=None,
        city=None,
        organization=None,
        contribution=0,
        rating=rating,
        maxRating=rating,
        lastOnlineTimeSeconds=1_790_000_000,
        registrationTimeSeconds=1_600_000_000,
        friendOfCount=0,
        titlePhoto='https://userpic.codeforces.org/no-title.jpg',
    )


def make_role(
    guild: MagicMock,
    role_id: int,
    name: str,
    *,
    position: int = 1,
    permissions: discord.Permissions | None = None,
) -> discord.Role:
    """A real role, so that discord_common's checks of it run as in a server."""
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={
            'id': role_id,
            'name': name,
            'position': position,
            'permissions': str((permissions or EVERYONE).value),
        },
    )


@pytest.fixture
def guild() -> MagicMock:
    """A server where @everyone may read and talk, and the bot has a role of
    its own; members and roles are added by the tests.
    """
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.name = 'Test Server'
    guild.unavailable = False
    guild.chunked = True
    guild.default_role = make_role(guild, GUILD_ID, '@everyone', position=0)
    guild.channels = []
    guild.roles = [guild.default_role]
    guild.me = MagicMock(spec=discord.Member)
    guild.me.joined_at = None  # there all along
    guild.me.top_role = make_role(
        guild, BOT_ROLE_ID, 'TLE', position=BOT_POSITION, permissions=EVERYONE
    )
    guild._members = {}
    guild.get_member.side_effect = guild._members.get
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )
    return guild


def make_member(
    guild: MagicMock,
    member_id: int = MEMBER_ID,
    *roles: discord.Role,
    joined_at: dt.datetime | None = None,
) -> MagicMock:
    """A member of ``guild`` with ``roles``; adding and removing roles updates them."""
    member = MagicMock(spec=discord.Member, id=member_id, guild=guild)
    member.mention = f'<@{member_id}>'
    member.display_name = f'Member {member_id % 1000}'
    member.name = member.display_name
    member.roles = list(roles)
    member.joined_at = joined_at
    member.bot = False
    member.guild_permissions = discord.Permissions.none()

    async def add_roles(*added: discord.Role, reason: str | None = None) -> None:
        member.roles = [*member.roles, *added]

    async def remove_roles(*removed: discord.Role, reason: str | None = None) -> None:
        member.roles = [role for role in member.roles if role not in removed]

    member.add_roles = AsyncMock(side_effect=add_roles)
    member.remove_roles = AsyncMock(side_effect=remove_roles)
    member.send = AsyncMock()
    guild._members[member_id] = member
    return member


@pytest.fixture
def member(guild: MagicMock) -> MagicMock:
    """The member who uses the commands."""
    return make_member(guild)


@pytest.fixture
def bot(user_db: UserDbConn) -> MagicMock:
    bot = MagicMock(spec=commands.Bot)
    bot.user_db = user_db
    return bot


@pytest.fixture
def cog(handles: ModuleType, bot: MagicMock) -> Any:
    return handles.Handles(bot)


@pytest.fixture
def ctx(guild: MagicMock, member: MagicMock) -> MagicMock:
    """The context of a prefix command that ``member`` uses; replies, and the
    message a reply returns, are recorded.
    """
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = guild
    ctx.author = member
    ctx.channel = MagicMock(spec=discord.TextChannel, id=CHANNEL_ID)
    ctx.interaction = None
    ctx.send = AsyncMock(return_value=MagicMock(spec=discord.Message))
    ctx.defer = AsyncMock()
    return ctx


def replies(ctx: MagicMock) -> list[str]:
    """What ``ctx``'s command sent: each message's text, or its embed's."""
    texts = []
    for sent in ctx.send.await_args_list:
        embed = sent.kwargs.get('embed')
        texts.append(embed.description if embed is not None else sent.args[0])
    return texts


def record_typing(ctx: MagicMock, steps: list[str]) -> None:
    """Record in ``steps`` when ``ctx``'s typing starts and when it ends."""

    @contextlib.asynccontextmanager
    async def typing(**kwargs: Any) -> AsyncIterator[None]:
        steps.append('typing')
        try:
            yield
        finally:
            steps.append('typed')

    ctx.typing = typing


def step(steps: list[str], name: str, result: object = None) -> AsyncMock:
    """A stand-in for a slow request that records ``name`` in ``steps``."""

    async def run(*args: Any, **kwargs: Any) -> object:
        steps.append(name)
        return result

    return AsyncMock(side_effect=run)


async def link(user_db: UserDbConn, member_id: int = MEMBER_ID) -> None:
    await user_db.handles.set_handle(member_id, GUILD_ID, HANDLE)


# The access rules alone decide who may use each command


def test_no_command_checks_roles_of_its_own(cog: Any) -> None:
    # /help lists what the access rules allow, so a role check of a command's
    # own would refuse what /help offers.
    commands_ = list(cog.walk_commands())

    assert len(commands_) == 23
    assert [command.qualified_name for command in commands_ if command.checks] == []


def test_gudgitters_can_be_used_once_every_20_seconds_by_each_member(
    cog: Any,
) -> None:
    command = cog.gudgitters

    assert command.cooldown is not None
    assert (command.cooldown.rate, command.cooldown.per) == (1, 20)
    assert command._buckets.type is commands.BucketType.user


def test_handle_unmagic_can_be_used_once_a_minute_by_each_member(
    cog: Any, handles: ModuleType
) -> None:
    # Each use asks Codeforces, through the queue that all commands share.
    command = cog.unmagic
    now = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.timezone.utc)
    # Members of their own: every copy of the command shares its cooldown.
    first, second = 1_400_000_000_000_000_901, 1_400_000_000_000_000_902

    def use(author_id: int) -> None:
        message = MagicMock(
            spec=discord.Message,
            author=SimpleNamespace(id=author_id),
            edited_at=None,
            created_at=now,
        )
        ctx: commands.Context[Any] = commands.Context(
            message=message, bot=cog.bot, view=StringView(''), prefix=';'
        )
        command._prepare_cooldowns(ctx)

    use(first)
    with pytest.raises(commands.CommandOnCooldown) as raised:
        use(first)
    use(second)  # another member isn't held back

    assert handles.UNMAGIC_COOLDOWN_SECONDS == 60
    assert raised.value.retry_after == pytest.approx(60)
    assert raised.value.type is commands.BucketType.user


# Slow commands type first, so that a slash command answers in time


async def test_handle_set_types_while_it_asks_codeforces(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: list[str] = []
    record_typing(ctx, steps)
    info = step(steps, 'request', [codeforces_user()])
    monkeypatch.setattr(cf.user, 'info', info)

    await type(cog).set.callback(cog, ctx, member, HANDLE.lower())

    assert steps == ['typing', 'request', 'typed']
    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) == HANDLE


async def test_handle_set_refuses_a_handle_codeforces_would_change(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codeforces would drop the characters and answer with no user.
    asked = AsyncMock()
    monkeypatch.setattr(cf, '_query_api', asked)

    with pytest.raises(cf.HandleInvalidError):
        await type(cog).set.callback(cog, ctx, member, '???')

    asked.assert_not_awaited()
    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) is None


async def test_handle_unmagic_types_while_it_asks_codeforces(
    cog: Any, ctx: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await link(user_db)
    steps: list[str] = []
    record_typing(ctx, steps)
    unchanged = {HANDLE: codeforces_user()}
    monkeypatch.setattr(cf, 'resolve_redirects', step(steps, 'request', unchanged))

    await type(cog).unmagic.callback(cog, ctx)

    assert steps == ['typing', 'request', 'typed']
    assert replies(ctx) == ['No linked handle has changed on Codeforces.']


async def test_handle_unmagic_without_a_linked_handle_says_so(
    handles: ModuleType, cog: Any, ctx: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []
    record_typing(ctx, steps)
    resolve = step(steps, 'request', {})
    monkeypatch.setattr(cf, 'resolve_redirects', resolve)
    ctx.command = MagicMock(spec=commands.Command)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).unmagic.callback(cog, ctx)

    assert str(raised.value) == (
        "You haven't linked a Codeforces handle, so there is none to update."
    )
    # It used to ask Codeforces about the handle None. Nothing was asked, so
    # its cooldown is given back.
    assert steps == []
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


def sent_embeds(ctx: MagicMock) -> list[list[discord.Embed]]:
    """The embeds of each message that ``ctx``'s command sent."""
    return [sent.kwargs['embeds'] for sent in ctx.send.await_args_list]


async def test_handle_unmagic_debug_asks_once_for_a_handle_typed_twice(
    cog: Any, ctx: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codeforces may answer once for a handle asked for twice, which matched
    # no handle with no user and failed.
    resolve = AsyncMock(return_value={'Tourist': codeforces_user('tourist')})
    monkeypatch.setattr(cf, 'resolve_redirects', resolve)

    await type(cog).unmagic_debug.callback(
        cog, ctx, 'Tourist', 'tourist', '+skip_filter', 'TOURIST', 'Petr'
    )

    resolve.assert_awaited_once_with(['Tourist', 'Petr'], True)
    [[embed]] = sent_embeds(ctx)
    assert embed.description == 'Resolved handles:\nTourist -> tourist'


async def test_handle_unmagic_debug_splits_a_long_answer(
    cog: Any, ctx: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One embed holds 4096 characters, and Discord refused a longer answer.
    typed = [f'handle{number:04}abcdefghijkl' for number in range(300)]
    renamed = {handle: codeforces_user(handle + 'renamed') for handle in typed}
    monkeypatch.setattr(cf, 'resolve_redirects', AsyncMock(return_value=renamed))

    await type(cog).unmagic_debug.callback(cog, ctx, *typed)

    messages = sent_embeds(ctx)
    embeds = [embed for message in messages for embed in message]
    assert len(embeds) > 1
    assert all(len(embed.description or '') <= 4096 for embed in embeds)
    assert all(
        len(message) <= 10 and sum(map(len, message)) <= 6000 for message in messages
    )
    lines = '\n'.join(embed.description or '' for embed in embeds).split('\n')
    assert lines == ['Resolved handles:'] + [
        f'{handle} -> {handle}renamed' for handle in typed
    ]


@pytest.mark.parametrize('args', [(), ('+skip_filter',)])
async def test_handle_unmagic_debug_without_a_handle_asks_for_one(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    resolve = AsyncMock(return_value={})
    monkeypatch.setattr(cf, 'resolve_redirects', resolve)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).unmagic_debug.callback(cog, ctx, *args)

    assert str(raised.value) == 'Give at least one handle.'
    resolve.assert_not_awaited()


async def test_handle_unmagic_all_types_while_it_asks_codeforces(
    cog: Any, ctx: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await link(user_db)
    steps: list[str] = []
    record_typing(ctx, steps)
    resolve = step(steps, 'request', {HANDLE: codeforces_user()})
    monkeypatch.setattr(cf, 'resolve_redirects', resolve)

    await type(cog).unmagic_all.callback(cog, ctx)

    assert steps == ['typing', 'request', 'typed']
    resolve.assert_awaited_once_with([HANDLE], skip_filter=True)


async def test_gudgitters_types_while_it_ranks_members(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: list[str] = []
    record_typing(ctx, steps)
    monkeypatch.setattr(user_db.gitgud, 'get_gudgitters', step(steps, 'request', []))

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).gudgitters.callback(cog, ctx)

    assert steps == ['typing', 'request', 'typed']
    assert str(raised.value) == (
        'Nobody here has solved a gitgud problem yet. Get one with `/gitgud`, and '
        'say you solved it with `/gotgud`.'
    )


async def test_roleupdate_now_types_while_it_asks_codeforces(
    cog: Any, ctx: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await link(user_db)
    steps: list[str] = []
    record_typing(ctx, steps)
    monkeypatch.setattr(cf.user, 'info', step(steps, 'request', [codeforces_user()]))

    await type(cog).now.callback(cog, ctx)

    assert steps == ['typing', 'request', 'typed']
    assert replies(ctx) == [
        'Updated the rank role of every member with a linked handle.'
    ]


@pytest.mark.parametrize('name', ['now', 'unmagic_all'])
async def test_staff_commands_for_every_member_wait_their_turn(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    # Refused part way for Codeforces' long queue, some members would be left
    # as they were.
    await link(user_db)
    counted: list[bool] = []

    async def info(**kwargs: Any) -> list[cf.User]:
        counted.append(cf._from_a_command())
        return [codeforces_user()]

    monkeypatch.setattr(cf.user, 'info', info)

    async def command() -> bool:
        cf.calls_from_command()
        await getattr(type(cog), name).callback(cog, ctx)
        return cf._from_a_command()

    assert await asyncio.create_task(command()) is True
    assert counted and not any(counted)


async def test_roleupdate_now_updates_the_others_and_says_which_it_could_not(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild = ctx.guild
    roles = rank_roles(guild, 'Specialist', 'Pupil')
    ranked = {
        'Expert_One': 1700,  # no role for Expert
        'Master_One': 2150,  # no role for Master
        'Refused_One': 1500,
        'Gone_One': 1500,
        'Pupil_One': 1300,
    }
    members = await linked_members(user_db, guild, ranked)
    members['Refused_One'].add_roles.side_effect = forbidden()
    codeforces = CodeforcesUsers(ranked, gone={'Gone_One'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)

    await type(cog).now.callback(cog, ctx)

    assert members['Pupil_One'].roles == [roles['Pupil']]
    [embed] = [call.kwargs['embed'] for call in ctx.send.await_args_list]
    assert embed.description == (
        'Updated the rank role of 1 of 5 members with a linked handle. Not updated:\n'
        '- 2 members whose rank has no role here: `Expert`, `Master`. Add a role '
        'named after each rank, then try again.\n'
        '- 1 member that Discord refused: my highest role must be above the rank '
        'roles, and I need the Manage Roles permission.\n'
        '- 1 member whose handle Codeforces no longer has.'
    )
    # The reply tells someone who can fix it: no warning.
    assert warned(caplog) == []


async def test_roleupdate_now_without_linked_members_says_so(
    handles: ModuleType, cog: Any, ctx: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = AsyncMock()
    monkeypatch.setattr(cf.user, 'info', info)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).now.callback(cog, ctx)

    assert str(raised.value) == (
        'No member of this server has linked a Codeforces handle.'
    )
    info.assert_not_awaited()


# Handles


async def test_handle_rget_finds_who_linked_a_handle(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    other = make_member(ctx.guild, OTHER_MEMBER_ID)
    await link(user_db, OTHER_MEMBER_ID)
    await user_db.handles.cache_cf_user(codeforces_user())

    await type(cog).rget.callback(cog, ctx, HANDLE.lower())

    assert replies(ctx) == [
        f'Handle for {other.mention} is currently set to'
        f' **[{SHOWN_HANDLE}](https://codeforces.com/profile/{HANDLE})**'
    ]


async def test_handle_rget_of_a_member_who_left_names_no_id(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # TLE keeps the handles of members who leave.
    await link(user_db, OTHER_MEMBER_ID)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).rget.callback(cog, ctx, HANDLE)

    assert str(raised.value) == (
        f'`{HANDLE}` was linked by someone who has left this server.'
    )
    assert str(OTHER_MEMBER_ID) not in str(raised.value)


async def test_handle_rget_of_a_handle_nobody_linked_says_so(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).rget.callback(cog, ctx, 'tourist')

    assert str(raised.value) == 'No member of this server has linked `tourist`.'


async def test_a_member_named_wrongly_is_answered_privately(
    cog: Any, ctx: MagicMock
) -> None:
    # ;handle remove !nobody: discord.py's handler used to log it as a bug.
    error = cf_common.FindMemberFailedError('nobody')

    await cog.cog_command_error(ctx, error)

    assert error.handled is True
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.kwargs['ephemeral'] is True
    assert replies(ctx) == ['Unable to convert `nobody` to a server member']


async def test_handle_remove_of_the_whole_server_is_refused(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # +server names every handle linked here: three, where one is unlinked.
    monkeypatch.setattr(cf_common, 'user_db', user_db)
    for member_id in (MEMBER_ID, OTHER_MEMBER_ID, THIRD_MEMBER_ID):
        await user_db.handles.set_handle(member_id, GUILD_ID, f'handle_{member_id}')

    with pytest.raises(cf_common.HandleCountOutOfBoundsError):
        await type(cog).remove.callback(cog, ctx, '+server')

    assert len(await user_db.handles.get_handles_for_guild(GUILD_ID)) == 3


async def test_updatestatus_says_how_many_members_it_marked(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await link(user_db)
    ctx.guild.members = [ctx.author, make_member(ctx.guild, OTHER_MEMBER_ID)]

    await type(cog)._updatestatus.callback(cog, ctx)

    assert replies(ctx) == [
        'Marked 1 member with a linked handle as active, and 0 who left as inactive.'
    ]


async def test_updatestatus_that_fails_leaves_every_handle_as_it_was(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # Readers never see every handle inactive, as they did between the reset
    # and the updates.
    await link(user_db)
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, 'someone_who_left')
    ctx.guild.members = [ctx.author]

    async def update() -> None:
        await type(cog)._updatestatus.callback(cog, ctx)

    assert await fails_cleanly_at_every_statement(user_db.database, update) == 2
    assert await user_db.handles.get_handles_for_guild(GUILD_ID) == [
        (MEMBER_ID, HANDLE)
    ]


# Members who join


def warned(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The captured records at WARNING or above, which reach the log channel."""
    return [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_a_linked_member_who_joins_gets_their_rank_role(
    cog: Any,
    guild: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expert = make_role(guild, EXPERT_ROLE_ID, 'Expert', position=2)
    guild.roles = [*guild.roles, expert]
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    info = AsyncMock(return_value=[codeforces_user(rating=1700)])
    monkeypatch.setattr(cf.user, 'info', info)

    await cog.on_member_join(member)

    info.assert_awaited_once_with(handles=[HANDLE])
    assert member.roles == [expert]


async def test_a_member_unlinked_as_they_join_gets_no_rank_role(
    cog: Any,
    guild: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rank_roles(guild, 'Expert')
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    # Their handle goes between the status update and the lookup.
    monkeypatch.setattr(user_db.handles, 'get_handle', AsyncMock(return_value=None))
    info = AsyncMock(return_value=[codeforces_user(rating=1700)])
    monkeypatch.setattr(cf.user, 'info', info)

    await cog.on_member_join(member)

    info.assert_not_awaited()
    assert member.roles == []


async def test_a_member_who_joins_where_updates_are_off_gets_no_rank_role(
    cog: Any,
    guild: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rank_roles(guild, 'Expert')
    await link(user_db)
    info = AsyncMock(return_value=[codeforces_user(rating=1700)])
    monkeypatch.setattr(cf.user, 'info', info)

    await cog.on_member_join(member)

    # The server manages rank roles itself.
    info.assert_not_awaited()
    assert member.roles == []


async def test_a_member_who_joins_while_codeforces_fails_is_only_logged(
    cog: Any,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Codeforces down, after the client's tries.
    error = cf.ClientError()
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    monkeypatch.setattr(cf.user, 'info', AsyncMock(side_effect=error))

    with caplog.at_level(logging.INFO):
        await cog.on_member_join(member)

    assert [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if record.name == cog.logger.name
    ] == [
        (
            logging.INFO,
            f'Rank role of member {MEMBER_ID}, who joined server {GUILD_ID}, not'
            f' updated: {error!r}',
        )
    ]
    assert warned(caplog) == []
    assert all(record.exc_info is None for record in caplog.records)
    assert member.roles == []


async def test_a_bug_when_a_member_joins_is_still_raised(
    cog: Any, member: MagicMock, user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    monkeypatch.setattr(cf.user, 'info', AsyncMock(side_effect=KeyError('rating')))

    with pytest.raises(KeyError):
        await cog.on_member_join(member)


@pytest.mark.parametrize(
    ('error', 'reported'),
    [(cf.ClientError(), False), (KeyError('rating'), True)],
    ids=['codeforces-down', 'bug'],
)
async def test_only_a_bug_when_a_member_joins_reaches_discords_handler(
    live_bot: commands.Bot,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reported: bool,
) -> None:
    # discord.py logs an event's exception as an error, with its traceback,
    # which the log channel posts.
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    monkeypatch.setattr(cf.user, 'info', AsyncMock(side_effect=error))

    with caplog.at_level(logging.INFO):
        live_bot.dispatch('member_join', member)
        # Wait for the listener, which discord.py runs as a task.
        await asyncio.gather(
            *(
                task
                for task in asyncio.all_tasks()
                if task.get_name().startswith('discord.py:')
            )
        )

    posted = [
        (record.name, record.levelno, record.getMessage()) for record in warned(caplog)
    ]
    if reported:
        assert posted == [
            ('discord.client', logging.ERROR, 'Ignoring exception in on_member_join')
        ]
        assert warned(caplog)[0].exc_info[1] is error
    else:
        assert posted == []


@pytest.mark.parametrize(
    ('countries', 'text'),
    [
        ((), 'No member of this server has linked a Codeforces handle.'),
        (
            ('Croatia',),
            'No member of this server from those countries has linked a '
            'Codeforces handle.',
        ),
    ],
    ids=['everyone', 'by country'],
)
async def test_handle_list_without_members_says_so(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    countries: tuple[str, ...],
    text: str,
) -> None:
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).list.callback(cog, ctx, *countries)

    assert str(raised.value) == text


# Signing in to Codeforces


@pytest.fixture
def signing_in(
    bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> oauth.OAuthStateStore:
    """Signing in to Codeforces set up, as OAUTH_* settings set it up."""
    monkeypatch.setattr(constants, 'OAUTH_CONFIGURED', True)
    monkeypatch.setattr(constants, 'OAUTH_CLIENT_ID', 'test-client')
    monkeypatch.setattr(constants, 'OAUTH_REDIRECT_URI', 'https://bot.test/callback')
    bot.oauth_state_store = oauth.OAuthStateStore()
    return bot.oauth_state_store


def pending_sign_in(store: oauth.OAuthStateStore) -> oauth.OAuthPending:
    (pending,) = store._pending.values()
    return pending


async def test_slash_identify_answers_privately_and_keeps_its_interaction(
    cog: Any, ctx: MagicMock, member: MagicMock, signing_in: oauth.OAuthStateStore
) -> None:
    ctx.interaction = MagicMock(spec=discord.Interaction)

    await type(cog).identify.callback(cog, ctx)

    # How it went is told through the interaction, as privately.
    assert pending_sign_in(signing_in).interaction is ctx.interaction
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.kwargs['ephemeral'] is True
    assert isinstance(ctx.send.await_args.kwargs['view'], discord.ui.View)
    member.send.assert_not_awaited()


async def test_prefix_identify_sends_the_link_by_direct_message(
    cog: Any, ctx: MagicMock, member: MagicMock, signing_in: oauth.OAuthStateStore
) -> None:
    await type(cog).identify.callback(cog, ctx)

    assert pending_sign_in(signing_in).interaction is None
    member.send.assert_awaited_once()
    assert member.send.await_args.args == (
        'Press the button to sign in to Codeforces, then confirm on the page that '
        "names your Discord account. The link works for 5 minutes, and I'll tell "
        'you here how it went.',
    )
    assert replies(ctx) == ["I've sent you the sign-in link in a direct message."]


async def test_prefix_identify_with_direct_messages_closed_says_so(
    cog: Any, ctx: MagicMock, member: MagicMock, signing_in: oauth.OAuthStateStore
) -> None:
    member.send.side_effect = discord.Forbidden(
        MagicMock(status=403, reason='Forbidden'), 'no'
    )

    await type(cog).identify.callback(cog, ctx)

    assert signing_in._pending == {}
    assert replies(ctx) == [
        "I couldn't send you a direct message. Allow direct messages from this "
        "server's members and try again, or use `/handle identify`."
    ]


async def test_identify_with_a_handle_says_to_ask_a_moderator(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    signing_in: oauth.OAuthStateStore,
) -> None:
    await link(user_db)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).identify.callback(cog, ctx)

    assert (
        str(raised.value)
        == oauth.ALREADY_LINKED_TEXT
        == (
            'You have already linked a Codeforces handle. To change it, ask a '
            'moderator.'
        )
    )
    assert signing_in._pending == {}


async def test_handle_set_forgets_the_members_sign_ins(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    signing_in: oauth.OAuthStateStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neither a sign-in started nor one waiting on the page can link anything
    # once a moderator has set the member's handle.
    started = signing_in.create(MEMBER_ID, GUILD_ID)
    sent_back = signing_in.create(MEMBER_ID, GUILD_ID)
    signing_in.consume(sent_back)
    waiting = signing_in.hold(sent_back, codeforces_user())
    assert waiting is not None
    others = signing_in.create(OTHER_MEMBER_ID, GUILD_ID)
    monkeypatch.setattr(cf.user, 'info', AsyncMock(return_value=[codeforces_user()]))

    await type(cog).set.callback(cog, ctx, member, HANDLE.lower())

    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) == HANDLE
    assert signing_in.consume(started) is None
    assert signing_in.take(waiting) is None
    assert signing_in.consume(others) is not None


async def test_a_refused_handle_set_forgets_no_sign_in(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    signing_in: oauth.OAuthStateStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another member has the handle, so nothing is set.
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, HANDLE)
    started = signing_in.create(MEMBER_ID, GUILD_ID)
    monkeypatch.setattr(cf.user, 'info', AsyncMock(return_value=[codeforces_user()]))

    with pytest.raises(handles.HandleCogError):
        await type(cog).set.callback(cog, ctx, member, HANDLE.lower())

    assert signing_in.consume(started) is not None


async def test_handle_set_without_sign_in_set_up_still_links(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cf.user, 'info', AsyncMock(return_value=[codeforces_user()]))

    await type(cog).set.callback(cog, ctx, member, HANDLE.lower())

    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) == HANDLE


async def test_identify_without_sign_in_set_up_says_so_plainly(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, 'OAUTH_CONFIGURED', False)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).identify.callback(cog, ctx)

    assert str(raised.value) == (
        "Signing in to Codeforces isn't set up for this bot. Ask a moderator to "
        'link your handle.'
    )


# /roleupdate


async def test_roleupdate_auto_turns_updates_on_and_off(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await type(cog).auto.callback(cog, ctx, 'on')
    assert await user_db.rank_updates.has_auto_role_update_enabled(GUILD_ID)

    await type(cog).auto.callback(cog, ctx, 'off')
    assert not await user_db.rank_updates.has_auto_role_update_enabled(GUILD_ID)

    assert replies(ctx) == [
        'Automatic rank role updates are on.',
        'Automatic rank role updates are off.',
    ]


async def test_roleupdate_auto_refuses_another_value_politely(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # It used to raise a ValueError, which members saw as a bug.
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).auto.callback(cog, ctx, 'maybe')

    assert str(raised.value) == 'Choose `on` or `off`.'
    assert not await user_db.rank_updates.has_auto_role_update_enabled(GUILD_ID)


async def test_roleupdate_channel_here_posts_rank_changes_in_this_channel(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await type(cog).channel.callback(cog, ctx, 'here')

    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) == CHANNEL_ID
    assert replies(ctx) == [
        'Rank changes will be posted in this channel after each rated contest.'
    ]


async def test_roleupdate_channel_here_refuses_a_thread(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    # The posts go to the channel found among the server's channels, which
    # leave threads out, so they never came.
    ctx.channel = MagicMock(
        spec=discord.Thread, id=CHANNEL_ID + 1, parent_id=CHANNEL_ID
    )

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).channel.callback(cog, ctx, 'here')

    assert str(raised.value) == NOT_IN_A_THREAD_MESSAGE
    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) is None
    ctx.send.assert_not_awaited()


async def test_roleupdate_channel_off_stops_the_posts(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    await user_db.rank_updates.set_rankup_channel(GUILD_ID, CHANNEL_ID)

    await type(cog).channel.callback(cog, ctx, 'off')

    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) is None
    assert replies(ctx) == ['Rank changes will no longer be posted after contests.']
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).channel.callback(cog, ctx, 'off')
    assert str(raised.value) == (
        "Rank changes aren't posted after contests, so there is nothing to stop."
    )


async def test_roleupdate_channel_refuses_another_value_politely(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).channel.callback(cog, ctx, 'maybe')

    assert str(raised.value) == 'Choose `here` or `off`.'
    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) is None
    ctx.send.assert_not_awaited()


@pytest.mark.parametrize('arg', ['here', 'off'])
async def test_roleupdate_publish_here_and_off_point_to_the_channel_command(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    arg: str,
) -> None:
    # A moderator may publish, but only an admin may choose the channel.
    await user_db.rank_updates.set_rankup_channel(GUILD_ID, CHANNEL_ID + 1)
    rating_changes = AsyncMock()
    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).publish.callback(cog, ctx, arg)

    assert str(raised.value) == (
        'Choosing the rank-change channel is now its own admin command: '
        f'`/roleupdate channel arg:{arg}`.'
    )
    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) == CHANNEL_ID + 1
    rating_changes.assert_not_awaited()
    ctx.send.assert_not_awaited()


async def test_roleupdate_publish_refuses_another_value_politely(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rating_changes = AsyncMock()
    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)

    # It used to raise a ValueError, which members saw as a bug.
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).publish.callback(cog, ctx, 'soon')

    assert str(raised.value) == 'Choose a contest ID, such as `1950`.'
    assert await user_db.rank_updates.get_rankup_channel(GUILD_ID) is None
    rating_changes.assert_not_awaited()
    ctx.defer.assert_not_awaited()


async def test_roleupdate_publish_of_an_unknown_contest_says_so(
    handles: ModuleType, cog: Any, ctx: MagicMock, bot: MagicMock
) -> None:
    bot.cf_cache = MagicMock()
    bot.cf_cache.contest_cache.get_contest.side_effect = ContestNotFound(CONTEST_ID)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))

    # ID as the bot's other texts write it.
    assert str(raised.value) == f'Contest with ID `{CONTEST_ID}` not found.'
    ctx.defer.assert_not_awaited()


@pytest.fixture
def contest(bot: MagicMock, make_contest: Callable[..., cf.Contest]) -> cf.Contest:
    """A finished contest, in the bot's cache of Codeforces contests."""
    contest = make_contest(id=CONTEST_ID, name='Codeforces Round 1950')
    bot.cf_cache = MagicMock()
    bot.cf_cache.contest_cache.get_contest.return_value = contest
    return contest


@pytest.mark.usefixtures('contest')
async def test_roleupdate_publish_of_a_contest_defers_before_asking_codeforces(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    make_rating_change: Callable[..., cf.RatingChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A slash command must answer within 3 seconds; Codeforces may be slower.
    await link(user_db)
    steps: list[str] = []
    ctx.defer.side_effect = lambda **kwargs: steps.append('defer')
    change = make_rating_change(
        contestId=CONTEST_ID, handle=HANDLE, oldRating=1550, newRating=1650
    )
    monkeypatch.setattr(cf.contest, 'ratingChanges', step(steps, 'request', [change]))

    await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))

    assert steps == ['defer', 'request']
    # The rank changes answer the command, in one message.
    ctx.send.assert_awaited_once()
    heading, ranks, increases = ctx.send.await_args.kwargs['embeds']
    assert heading.title == 'Codeforces Round 1950'
    assert ranks.description == (
        f'<@{MEMBER_ID}> [{SHOWN_HANDLE}](https://codeforces.com/profile/{HANDLE}):'
        ' Specialist \N{LONG RIGHTWARDS ARROW} Expert'
    )
    assert increases.author.name == 'Top rating increases'
    ctx.channel.send.assert_not_awaited()


@pytest.mark.usefixtures('contest')
async def test_roleupdate_publish_sends_the_rank_changes_in_as_few_messages_as_fit(
    cog: Any,
    ctx: MagicMock,
    make_rating_change: Callable[..., cf.RatingChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    changes = [make_rating_change(contestId=CONTEST_ID)]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=changes))
    embeds = [discord.Embed(description=f'Rank changes {n}') for n in range(12)]
    cog._make_rankup_embeds = AsyncMock(return_value=embeds)

    await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))

    assert ctx.send.await_args_list == [
        call(embeds=embeds[:10]),
        call(embeds=embeds[10:]),
    ]
    ctx.channel.send.assert_not_awaited()


# /role


def ping_role(guild: MagicMock, **kwargs: Any) -> discord.Role:
    """The role pinged about duels, in ``guild``: below the bot's highest role,
    and granting nothing more than @everyone has, unless ``kwargs`` say so.
    """
    kwargs.setdefault('position', 3)
    role = make_role(guild, PING_ROLE_ID, 'Duelist', **kwargs)
    guild.roles = [*guild.roles, role]
    return role


async def test_role_give_hands_out_a_role_for_pings(
    cog: Any, ctx: MagicMock, member: MagicMock
) -> None:
    role = ping_role(ctx.guild)

    await type(cog).role.callback(cog, ctx, 'give', 'duel')

    member.add_roles.assert_awaited_once_with(
        role, reason='Member asked for duel pings'
    )
    assert replies(ctx) == ['You now have the role for duel pings.']


@pytest.mark.parametrize(
    ('kwargs', 'problem'),
    [
        (
            {'permissions': discord.Permissions(manage_messages=True)},
            'it grants Manage Messages',
        ),
        (
            {'permissions': discord.Permissions(embed_links=True)},
            'it grants permissions beyond what everyone has',
        ),
        ({'position': BOT_POSITION + 1}, 'it is not below my highest role'),
    ],
    ids=['moderation', 'permissions', 'above the bot'],
)
async def test_role_give_refuses_a_role_that_is_more_than_pings(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    kwargs: dict[str, Any],
    problem: str,
) -> None:
    ping_role(ctx.guild, **kwargs)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).role.callback(cog, ctx, 'give', 'duel')

    assert str(raised.value) == (
        f"I can't give you the role for duel pings: {problem}. Ask an admin to "
        'fix the role.'
    )
    member.add_roles.assert_not_awaited()


async def test_role_give_refuses_a_role_the_bot_uses_for_access(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The trusted role, set by its id, happens to be called Duelist.
    ping_role(ctx.guild)
    monkeypatch.setattr(constants, 'TLE_TRUSTED', PING_ROLE_ID)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).role.callback(cog, ctx, 'give', 'duel')

    assert 'the bot uses it to decide what members may do' in str(raised.value)
    assert str(PING_ROLE_ID) not in str(raised.value)
    member.add_roles.assert_not_awaited()


async def test_role_give_refuses_a_ping_role_that_is_a_rank_role_too(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
) -> None:
    # Kept for both, as before /access role refused a role kept for another
    # purpose. A member who gave it to themselves would keep it: the rank
    # update only touches members with a linked handle.
    role = ping_role(ctx.guild)
    await user_db.set_bot_role(GUILD_ID, 'ping:duel', role.id)
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', role.id)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).role.callback(cog, ctx, 'give', 'duel')

    assert str(raised.value) == (
        "I can't give you the role for duel pings: the bot gives it for rank "
        'Expert. Ask an admin to fix the role.'
    )
    member.add_roles.assert_not_awaited()


async def test_role_remove_still_takes_back_a_rank_role(
    cog: Any, ctx: MagicMock, member: MagicMock, user_db: UserDbConn
) -> None:
    role = ping_role(ctx.guild)
    await user_db.set_bot_role(GUILD_ID, 'ping:duel', role.id)
    await user_db.set_bot_role(GUILD_ID, 'rank:expert', role.id)
    member.roles = [role]

    await type(cog).role.callback(cog, ctx, 'remove', 'duel')

    assert member.roles == []


async def test_role_remove_takes_the_role_back(
    cog: Any, ctx: MagicMock, member: MagicMock
) -> None:
    role = ping_role(ctx.guild)
    member.roles = [role]

    await type(cog).role.callback(cog, ctx, 'remove', 'duel')

    assert member.roles == []
    assert replies(ctx) == ['You no longer have the role for duel pings.']


@pytest.mark.parametrize(
    ('action', 'holds', 'text'),
    [
        ('give', True, 'You already have the role for duel pings.'),
        ('remove', False, "You don't have the role for duel pings."),
    ],
)
async def test_role_says_when_there_is_nothing_to_change(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    action: str,
    holds: bool,
    text: str,
) -> None:
    role = ping_role(ctx.guild)
    member.roles = [role] if holds else []

    await type(cog).role.callback(cog, ctx, action, 'duel')

    assert replies(ctx) == [text]
    member.add_roles.assert_not_awaited()
    member.remove_roles.assert_not_awaited()


@pytest.mark.parametrize(
    ('action', 'which', 'text'),
    [
        ('take', 'duel', 'Choose `give` to take the role, or `remove` to drop it.'),
        ('give', 'chess', 'Choose `duel` or `vc`.'),
        ('give', 'vc', 'This server has no role for virtual contest pings.'),
    ],
    ids=['action', 'which', 'missing role'],
)
async def test_role_refuses_what_it_cannot_do_without_naming_roles(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    action: str,
    which: str,
    text: str,
) -> None:
    ping_role(ctx.guild)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).role.callback(cog, ctx, action, which)

    assert str(raised.value) == text


# Mistyped choices, through discord.py's argument parsing


@pytest.fixture
async def live_bot(handles: ModuleType, user_db: UserDbConn) -> AsyncIterator[Any]:
    """A real bot with the cog, which answers errors as TLE's bot does."""
    from tle.util import discord_common

    bot = commands.Bot(command_prefix=';', intents=discord.Intents.none())
    # As login() would: discord.py dispatches a command's error as an event.
    bot.loop = asyncio.get_running_loop()
    await bot.add_cog(handles.Handles(bot))
    bot.user_db = user_db
    bot.add_listener(discord_common.bot_error_handler, 'on_command_error')
    yield bot
    await bot.close()


async def run(bot: commands.Bot, member: MagicMock, typed: str) -> Any:
    """Run the prefix command ``typed``, as ;typed, by ``member``; its context,
    whose replies are recorded.
    """
    message = MagicMock(spec=discord.Message, guild=member.guild, author=member)
    message.content = f';{typed}'
    view = StringView(typed)
    invoked = view.get_word()
    ctx = commands.Context(
        message=message, bot=bot, view=view, prefix=';', invoked_with=invoked
    )
    ctx.command = bot.get_command(invoked)
    ctx.send = AsyncMock()  # type: ignore[method-assign]
    await bot.invoke(ctx)
    # Wait for the error handler, which discord.py runs as a task.
    pending = [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith('discord.py:')
    ]
    await asyncio.gather(*pending)
    return ctx


@pytest.mark.parametrize(
    ('typed', 'text'),
    [
        ('roleupdate auto maybe', 'Choose `on` or `off`.'),
        ('roleupdate auto', 'Choose `on` or `off`.'),
        ('roleupdate channel maybe', 'Choose `here` or `off`.'),
        ('roleupdate channel', 'Choose `here` or `off`.'),
        ('roleupdate publish', 'Choose a contest ID, such as `1950`.'),
        ('role', 'Choose `give` to take the role, or `remove` to drop it.'),
        ('role give', 'Choose `duel` or `vc`.'),
    ],
)
async def test_a_choice_typed_wrongly_gets_the_choices_once(
    live_bot: commands.Bot, member: MagicMock, typed: str, text: str
) -> None:
    ctx = await run(live_bot, member, typed)

    # discord.py's own reply would name the option, such as arg, instead.
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args.kwargs['ephemeral'] is True
    assert ctx.send.await_args.kwargs['embed'].description == text


async def test_roleupdate_auto_offers_on_and_off_as_a_slash_command(
    live_bot: commands.Bot,
) -> None:
    group = live_bot.tree.get_command('roleupdate')
    assert isinstance(group, discord.app_commands.Group)
    auto = group.get_command('auto')
    assert isinstance(auto, discord.app_commands.Command)

    (option,) = auto.parameters

    assert option.name == 'arg'
    assert [choice.value for choice in option.choices] == ['on', 'off']
    assert option.description == (
        'on to update rank roles after each rated contest; off to stop'
    )


async def test_roleupdate_channel_offers_here_and_off_as_a_slash_command(
    live_bot: commands.Bot,
) -> None:
    group = live_bot.tree.get_command('roleupdate')
    assert isinstance(group, discord.app_commands.Group)
    channel = group.get_command('channel')
    assert isinstance(channel, discord.app_commands.Command)

    (option,) = channel.parameters

    assert option.name == 'arg'
    assert [choice.value for choice in option.choices] == ['here', 'off']
    assert option.description == (
        'here to post rank changes in this channel after each rated contest; '
        'off to stop'
    )


# The trusted role, which replies never name


@pytest.fixture
def trusted_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE_TRUSTED holds a role's id, which no reply may show."""
    monkeypatch.setattr(constants, 'TLE_TRUSTED', TRUSTED_ROLE_ID)


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_refer_without_a_trusted_role_names_no_id(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    other = make_member(ctx.guild, OTHER_MEMBER_ID)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).refer.callback(cog, ctx, other)

    assert str(raised.value) == NO_TRUSTED_ROLE


async def test_role_give_needs_you_still_in_the_server(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    ping_role(ctx.guild)
    # A slash command run just after leaving: discord.py gives a User.
    ctx.author = MagicMock(spec=discord.User, id=MEMBER_ID)

    with pytest.raises(handles.HandleCogError, match='no longer a member'):
        await type(cog).role.callback(cog, ctx, 'give', 'duel')


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_refer_needs_you_still_in_the_server(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    trusted = make_role(ctx.guild, TRUSTED_ROLE_ID, 'Veterans', position=2)
    ctx.guild.roles = [*ctx.guild.roles, trusted]
    other = make_member(ctx.guild, OTHER_MEMBER_ID)
    ctx.author = MagicMock(spec=discord.User, id=MEMBER_ID)

    with pytest.raises(handles.HandleCogError, match='no longer a member'):
        await type(cog).refer.callback(cog, ctx, other)

    assert other.roles == []


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_refer_makes_another_member_trusted(
    cog: Any, ctx: MagicMock, member: MagicMock
) -> None:
    trusted = make_role(ctx.guild, TRUSTED_ROLE_ID, 'Veterans', position=2)
    ctx.guild.roles = [*ctx.guild.roles, trusted]
    other = make_member(ctx.guild, OTHER_MEMBER_ID)

    await type(cog).refer.callback(cog, ctx, other)

    assert other.roles == [trusted]
    assert replies(ctx) == [
        f'{other.mention} is now trusted, referred by {member.mention}.'
    ]


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_refer_that_discord_refuses_says_why(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    trusted = make_role(ctx.guild, TRUSTED_ROLE_ID, 'Veterans', position=2)
    ctx.guild.roles = [*ctx.guild.roles, trusted]
    other = make_member(ctx.guild, OTHER_MEMBER_ID)
    other.add_roles.side_effect = discord.Forbidden(
        MagicMock(status=403, reason='Forbidden'), 'Missing Permissions'
    )

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).refer.callback(cog, ctx, other)

    assert str(raised.value) == TRUSTED_ROLE_REFUSED
    ctx.send.assert_not_awaited()


async def test_handle_refer_leaves_members_in_purgatory_alone(
    cog: Any, ctx: MagicMock
) -> None:
    purgatory = make_role(ctx.guild, PURGATORY_ROLE_ID, 'Purgatory', position=2)
    ctx.guild.roles = [*ctx.guild.roles, purgatory]
    other = make_member(ctx.guild, OTHER_MEMBER_ID, purgatory)

    await type(cog).refer.callback(cog, ctx, other)

    assert replies(ctx) == [
        f"{other.mention} is in purgatory, so they can't be made trusted."
    ]
    other.add_roles.assert_not_awaited()


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_grandfather_without_a_trusted_role_names_no_id(
    handles: ModuleType, cog: Any, ctx: MagicMock
) -> None:
    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).grandfather.callback(cog, ctx)

    assert str(raised.value) == NO_TRUSTED_ROLE


@pytest.mark.usefixtures('trusted_by_id')
async def test_handle_grandfather_reports_what_it_did(cog: Any, ctx: MagicMock) -> None:
    trusted = make_role(ctx.guild, TRUSTED_ROLE_ID, 'Veterans', position=2)
    purgatory = make_role(ctx.guild, PURGATORY_ROLE_ID, 'Purgatory', position=2)
    ctx.guild.roles = [*ctx.guild.roles, trusted, purgatory]
    early = dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc)
    late = dt.datetime(2025, 6, 1, tzinfo=dt.timezone.utc)
    old = make_member(ctx.guild, 1, joined_at=early)
    ctx.guild.members = [
        old,
        make_member(ctx.guild, 2, joined_at=late),
        make_member(ctx.guild, 3, trusted, joined_at=early),
        make_member(ctx.guild, 4, purgatory, joined_at=early),
    ]

    await type(cog).grandfather.callback(cog, ctx)

    assert old.roles == [trusted]
    assert replies(ctx) == [
        'Checking 4 members, to make those who joined before 21 April 2025 trusted…'
    ]
    status = ctx.send.return_value
    status.edit.assert_awaited_once_with(
        content='Done: I checked 4 members.\n'
        '- Made trusted: 1\n'
        '- Already trusted: 1\n'
        '- Joined on or after 21 April 2025, or unknown: 1\n'
        '- Could not be made trusted: 0\n'
        '- In purgatory: 1\n'
    )


# Rank updates: each member and each server on its own

OTHER_GUILD_ID = GUILD_ID + 1
RANKUP_CHANNEL_ID = CHANNEL_ID + 1
RANK_ROLE_IDS = iter(range(1_400_000_000_000_000_100, 1_400_000_000_000_001_000))
MEMBER_IDS = iter(range(1_200_000_000_000_000_100, 1_200_000_000_000_001_000))
CONTEST = cf.Contest(
    id=CONTEST_ID,
    name='Codeforces Round 1950',
    startTimeSeconds=1_700_000_000,
    durationSeconds=7200,
    type='CF',
    phase='FINISHED',
    preparedBy=None,
)


def rank_roles(guild: MagicMock, *names: str) -> dict[str, discord.Role]:
    """Roles named after the ranks ``names``, below the bot's, in ``guild``."""
    roles = {
        name: make_role(guild, next(RANK_ROLE_IDS), name, position=2) for name in names
    }
    guild.roles = [*guild.roles, *roles.values()]
    return roles


async def linked_members(
    user_db: UserDbConn, guild: MagicMock, handles: Any
) -> dict[str, MagicMock]:
    """A member of ``guild`` for each of ``handles``, linked to it, by handle."""
    members = {}
    for handle in handles:
        member = make_member(guild, next(MEMBER_IDS))
        await user_db.handles.set_handle(member.id, guild.id, handle)
        members[handle] = member
    return members


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(
        MagicMock(status=403, reason='Forbidden'), 'Missing Permissions'
    )


class CodeforcesUsers:
    """Codeforces' answers to user.info: each handle's account, with its
    rating; a handle in ``gone`` is refused, as Codeforces does, and one in
    ``renamed`` is answered under its new handle. Each request is recorded.
    """

    def __init__(
        self,
        ratings: dict[str, int],
        *,
        gone: set[str] = frozenset(),
        renamed: dict[str, str] | None = None,
        errors: dict[str, Exception] | None = None,
    ) -> None:
        self.ratings = ratings
        self.gone = gone
        self.renamed = renamed or {}
        self.errors = errors or {}
        self.requests: list[list[str]] = []

    async def info(self, *, handles: Any) -> list[cf.User]:
        handles = list(handles)
        self.requests.append(handles)
        for handle in handles:
            if handle in self.errors:
                raise self.errors[handle]
            if handle in self.gone:
                raise cf.HandleNotFoundError(
                    f'handles: User with handle {handle} not found', handle
                )
        return [
            codeforces_user(self.renamed.get(handle, handle), self.ratings.get(handle))
            for handle in handles
        ]


def change(handle: str, old: int, new: int) -> cf.RatingChange:
    return cf.RatingChange(
        contestId=CONTEST_ID,
        contestName=CONTEST.name,
        handle=handle,
        rank=1,
        ratingUpdateTimeSeconds=1_700_010_000,
        oldRating=old,
        newRating=new,
    )


async def rankup_channel(user_db: UserDbConn, guild: MagicMock) -> MagicMock:
    """The channel where ``guild`` posts rank changes; posts are recorded."""
    channel = MagicMock(spec=discord.TextChannel, id=RANKUP_CHANNEL_ID + guild.id)
    channel.send = AsyncMock()
    guild.get_channel.side_effect = {channel.id: channel}.get
    await user_db.rank_updates.set_rankup_channel(guild.id, channel.id)
    return channel


def other_guild() -> MagicMock:
    """Another server, with the same make-up as ``guild``."""
    guild = MagicMock(spec=discord.Guild, id=OTHER_GUILD_ID)
    guild.name = 'Other Server'
    guild.unavailable = False
    guild.chunked = True
    guild.default_role = make_role(guild, OTHER_GUILD_ID, '@everyone', position=0)
    guild.channels = []
    guild.roles = [guild.default_role]
    guild.me = MagicMock(spec=discord.Member)
    guild.me.joined_at = None  # there all along
    guild.me.top_role = make_role(
        guild, BOT_ROLE_ID + 1, 'TLE', position=BOT_POSITION, permissions=EVERYONE
    )
    guild._members = {}
    guild.get_member.side_effect = guild._members.get
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )
    return guild


async def after_contest(
    cog: Any, bot: MagicMock, guilds: list[MagicMock], changes: list[cf.RatingChange]
) -> None:
    """Run the update that follows the rating changes of CONTEST."""
    bot.guilds = guilds
    bot.cf_cache = MagicMock()
    bot.cf_cache.rating_changes_cache.get_rating_changes_for_handle = AsyncMock(
        return_value=[None, None]
    )
    event = events.RatingChangesUpdate(contest=CONTEST, rating_changes=changes)
    await type(cog)._on_rating_changes.func(cog, event)


def records(caplog: pytest.LogCaptureFixture, cog: Any) -> list[tuple[int, str, bool]]:
    """The cog's log records: level, text, and whether it has a traceback."""
    return [
        (record.levelno, record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == cog.logger.name
    ]


async def test_an_unknown_handle_is_logged_and_the_others_still_get_their_roles(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roles = rank_roles(guild, 'Expert', 'Specialist')
    members = await linked_members(user_db, guild, ['Alice_E', 'Gone_G', 'Carol_S'])
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    channel = await rankup_channel(user_db, guild)
    # Gone_G's account is gone, and Carol_S's renamed: Codeforces answers it
    # under its new handle, so only the handle asked for tells whose it is,
    # and the new one is saved.
    codeforces = CodeforcesUsers(
        {'Alice_E': 1700, 'Carol_S': 1500},
        gone={'Gone_G'},
        renamed={'Carol_S': 'Carol_New'},
    )
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await after_contest(
        cog,
        bot,
        [guild],
        [change('Alice_E', 1600, 1700), change('Carol_S', 1450, 1500)],
    )

    # Asked again without the handle Codeforces doesn't know.
    assert codeforces.requests == [
        ['Alice_E', 'Carol_S', 'Gone_G'],
        ['Alice_E', 'Carol_S'],
    ]
    assert members['Alice_E'].roles == [roles['Expert']]
    assert members['Carol_S'].roles == [roles['Specialist']]
    assert members['Gone_G'].roles == []
    gone = members['Gone_G'].id
    carol = members['Carol_S'].id
    assert await user_db.handles.get_handle(carol, GUILD_ID) == 'Carol_New'
    assert records(caplog, cog) == [
        (
            logging.INFO,
            f'Handle Carol_S of member {carol} in server Test Server ({GUILD_ID}) '
            'renamed to Carol_New, as Codeforces now calls it.',
            False,
        ),
        (
            logging.INFO,
            f'Rank role of member {gone} (Gone_G) in server Test Server '
            f'({GUILD_ID}) not updated: handle not found',
            False,
        ),
        (
            logging.WARNING,
            f'Server Test Server ({GUILD_ID}): 1 rank role not updated: handle not '
            'found for 1.',
            False,
        ),
        (
            logging.INFO,
            f'Rank update for contest {CONTEST_ID} finished in 1 servers.',
            False,
        ),
    ]
    channel.send.assert_awaited_once()


async def test_a_member_discord_refuses_is_logged_and_the_others_and_the_post_go_on(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roles = rank_roles(guild, 'Expert')
    members = await linked_members(user_db, guild, ['Alice_E', 'Bob_E'])
    members['Alice_E'].add_roles.side_effect = forbidden()
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    channel = await rankup_channel(user_db, guild)
    monkeypatch.setattr(
        cf.user, 'info', CodeforcesUsers({'Alice_E': 1700, 'Bob_E': 1700}).info
    )
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    assert members['Bob_E'].roles == [roles['Expert']]
    refused = members['Alice_E'].id
    assert records(caplog, cog)[:2] == [
        (
            logging.INFO,
            f'Rank role of member {refused} (Alice_E) in server Test Server '
            f'({GUILD_ID}) not updated: refused by Discord (Missing Permissions)',
            False,
        ),
        (
            logging.WARNING,
            f'Server Test Server ({GUILD_ID}): 1 rank role not updated: refused by '
            'Discord (Missing Permissions) for 1.',
            False,
        ),
    ]
    channel.send.assert_awaited_once()


async def test_a_rank_without_a_role_is_logged_and_the_others_still_get_theirs(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roles = rank_roles(guild, 'Expert')
    members = await linked_members(user_db, guild, ['Master_M', 'Bob_E'])
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    channel = await rankup_channel(user_db, guild)
    monkeypatch.setattr(
        cf.user, 'info', CodeforcesUsers({'Master_M': 2150, 'Bob_E': 1700}).info
    )
    caplog.set_level(logging.WARNING, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Master_M', 2000, 2150)])

    assert members['Master_M'].roles == []
    assert members['Bob_E'].roles == [roles['Expert']]
    assert records(caplog, cog) == [
        (
            logging.WARNING,
            f'Server Test Server ({GUILD_ID}): 1 rank role not updated: no role for '
            'rank Master for 1.',
            False,
        )
    ]
    channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    ('error', 'level', 'traceback'),
    [
        (KeyError('rating'), logging.ERROR, True),
        (cf.ClientError(), logging.INFO, False),
    ],
    ids=['bug', 'codeforces-down'],
)
async def test_an_error_in_one_of_two_servers_leaves_the_other_updated(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    level: int,
    traceback: bool,
) -> None:
    rank_roles(guild, 'Expert')
    await linked_members(user_db, guild, ['Broken_B'])
    elsewhere = other_guild()
    roles = rank_roles(elsewhere, 'Expert')
    members = await linked_members(user_db, elsewhere, ['Bob_E'])
    for server in (GUILD_ID, OTHER_GUILD_ID):
        await user_db.rank_updates.enable_auto_role_update(server)
    channels = [await rankup_channel(user_db, server) for server in (guild, elsewhere)]
    codeforces = CodeforcesUsers({'Bob_E': 1700}, errors={'Broken_B': error})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await after_contest(
        cog,
        bot,
        [guild, elsewhere],
        [change('Broken_B', 1500, 1600), change('Bob_E', 1500, 1700)],
    )

    # The other server is updated, and both post their rank changes.
    assert members['Bob_E'].roles == [roles['Expert']]
    for channel in channels:
        channel.send.assert_awaited_once()
    failed = [entry for entry in records(caplog, cog) if 'Test Server' in entry[1]]
    text = (
        f'Rank roles of server Test Server ({GUILD_ID}) not updated after contest '
        f'{CONTEST_ID}'
    )
    if traceback:
        assert failed == [(level, text, True)]
        [record] = [r for r in caplog.records if r.exc_info is not None]
        assert record.exc_info[1] is error
    else:
        assert failed == [(level, f'{text}: {error!r}', False)]
    assert records(caplog, cog)[-1] == (
        logging.INFO,
        f'Rank update for contest {CONTEST_ID} finished in 2 servers.',
        False,
    )


async def test_rank_changes_discord_refuses_to_post_are_warned(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await linked_members(user_db, guild, ['Bob_E'])
    channel = await rankup_channel(user_db, guild)
    channel.send.side_effect = forbidden()
    caplog.set_level(logging.WARNING, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    [(level, text, traceback)] = records(caplog, cog)
    assert (level, traceback) == (logging.WARNING, False)
    assert text.startswith(
        f'Rank changes of contest {CONTEST_ID} not posted in server Test Server '
        f'({GUILD_ID}): Forbidden('
    )


async def test_rank_changes_for_a_channel_that_is_gone_are_warned(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await linked_members(user_db, guild, ['Bob_E'])
    await user_db.rank_updates.set_rankup_channel(GUILD_ID, RANKUP_CHANNEL_ID)
    guild.get_channel.side_effect = {}.get
    caplog.set_level(logging.WARNING, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    assert records(caplog, cog) == [
        (
            logging.WARNING,
            f'Rank changes of contest {CONTEST_ID} not posted in server Test Server '
            f'({GUILD_ID}): its channel {RANKUP_CHANNEL_ID} is gone.',
            False,
        )
    ]


async def test_rank_changes_for_a_channel_that_takes_no_messages_are_warned(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Such as a category or a forum, if the channel's id now names one.
    await linked_members(user_db, guild, ['Bob_E'])
    await user_db.rank_updates.set_rankup_channel(GUILD_ID, RANKUP_CHANNEL_ID)
    category = MagicMock(spec=discord.CategoryChannel, id=RANKUP_CHANNEL_ID)
    guild.get_channel.side_effect = {RANKUP_CHANNEL_ID: category}.get
    caplog.set_level(logging.WARNING, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    assert records(caplog, cog) == [
        (
            logging.WARNING,
            f'Rank changes of contest {CONTEST_ID} not posted in server Test Server '
            f"({GUILD_ID}): its channel {RANKUP_CHANNEL_ID} doesn't take messages.",
            False,
        )
    ]


async def test_a_server_with_automatic_updates_off_only_gets_the_post(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rank_roles(guild, 'Expert')
    members = await linked_members(user_db, guild, ['Bob_E'])
    channel = await rankup_channel(user_db, guild)
    info = AsyncMock()
    monkeypatch.setattr(cf.user, 'info', info)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    info.assert_not_awaited()
    assert members['Bob_E'].roles == []
    channel.send.assert_awaited_once()


@pytest.mark.parametrize('trouble', ['gone', 'no role', 'refused'])
async def test_a_member_who_joins_but_cannot_get_a_rank_role_is_logged(
    live_bot: commands.Bot,
    guild: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    await link(user_db)
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    if trouble != 'no role':
        rank_roles(guild, 'Expert')
    if trouble == 'refused':
        member.add_roles.side_effect = forbidden()
    codeforces = CodeforcesUsers(
        {HANDLE: 1700}, gone={HANDLE} if trouble == 'gone' else set()
    )
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    reason = {
        'gone': 'handle not found',
        'no role': 'no role for rank Expert',
        'refused': 'refused by Discord (Missing Permissions)',
    }[trouble]

    with caplog.at_level(logging.INFO):
        live_bot.dispatch('member_join', member)
        await asyncio.gather(
            *(
                task
                for task in asyncio.all_tasks()
                if task.get_name().startswith('discord.py:')
            )
        )

    cog = live_bot.get_cog('Handles')
    assert records(caplog, cog) == [
        (
            logging.INFO,
            f'Rank role of member {MEMBER_ID} ({HANDLE}) in server Test Server '
            f'({GUILD_ID}) not updated: {reason}',
            False,
        ),
        (
            logging.WARNING,
            f'Server Test Server ({GUILD_ID}): 1 rank role not updated: {reason} '
            'for 1.',
            False,
        ),
    ]
    # Nothing reaches discord.py's handler, which would post a traceback.
    assert [record.name for record in warned(caplog)] == [cog.logger.name]
    assert member.roles == []


async def test_a_bug_while_updating_a_member_is_logged_with_its_traceback(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rank_roles(guild, 'Expert')
    members = await linked_members(user_db, guild, ['Bob_E'])
    bug = KeyError('role')
    members['Bob_E'].add_roles.side_effect = bug
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    channel = await rankup_channel(user_db, guild)
    monkeypatch.setattr(cf.user, 'info', CodeforcesUsers({'Bob_E': 1700}).info)
    caplog.set_level(logging.WARNING, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bob_E', 1500, 1700)])

    # Not taken for Discord's refusal: a bug, with its traceback.
    assert records(caplog, cog) == [
        (
            logging.ERROR,
            f'Rank roles of server Test Server ({GUILD_ID}) not updated after '
            f'contest {CONTEST_ID}',
            True,
        )
    ]
    [record] = [r for r in caplog.records if r.exc_info is not None]
    assert record.exc_info[1] is bug
    channel.send.assert_awaited_once()


async def test_roleupdate_now_counts_members_discord_failed_for(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roles = rank_roles(ctx.guild, 'Expert')
    members = await linked_members(user_db, ctx.guild, ['Alice_E', 'Bob_E'])
    down = discord.HTTPException(MagicMock(status=503, reason='Unavailable'), 'down')
    members['Alice_E'].add_roles.side_effect = down
    ratings = {'Alice_E': 1700, 'Bob_E': 1700}
    monkeypatch.setattr(cf.user, 'info', CodeforcesUsers(ratings).info)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await type(cog).now.callback(cog, ctx)

    # Not taken for a refusal, and the next member is updated all the same.
    assert members['Bob_E'].roles == [roles['Expert']]
    assert records(caplog, cog) == [
        (
            logging.INFO,
            f'Rank role of member {members["Alice_E"].id} (Alice_E) in server Test '
            f'Server ({GUILD_ID}) not updated: Discord failed (503 down)',
            False,
        )
    ]
    [embed] = [call.kwargs['embed'] for call in ctx.send.await_args_list]
    assert embed.description == (
        'Updated the rank role of 1 of 2 members with a linked handle. Not updated:\n'
        '- 1 member as Discord failed. Try again later.'
    )


async def test_role_give_refuses_a_name_several_roles_have(
    handles: ModuleType, cog: Any, ctx: MagicMock, member: MagicMock
) -> None:
    ping_role(ctx.guild)
    ctx.guild.roles = [
        *ctx.guild.roles,
        make_role(ctx.guild, PING_ROLE_ID + 50, 'Duelist', position=3),
    ]

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).role.callback(cog, ctx, 'give', 'duel')

    assert str(raised.value) == (
        '2 roles here are named `Duelist`, so I give none for duel pings. Ask an '
        'admin to choose one with `/access role duel`.'
    )
    member.add_roles.assert_not_awaited()


async def test_handle_refer_refuses_a_trusted_name_several_roles_have(
    handles: ModuleType, cog: Any, ctx: MagicMock, guild: MagicMock
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID)
    guild.roles = [
        *guild.roles,
        make_role(guild, TRUSTED_ROLE_ID, 'Trusted', position=2),
        make_role(guild, TRUSTED_ROLE_ID + 50, 'Trusted', position=2),
    ]

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).refer.callback(cog, ctx, target)

    assert str(raised.value) == (
        "Several roles here have the trusted role's name, so I give none. Ask a "
        'member with Manage Server to choose it with `/access staff-role`.'
    )
    target.add_roles.assert_not_awaited()


async def test_handle_refer_gives_the_trusted_role_the_server_chose(
    cog: Any, ctx: MagicMock, guild: MagicMock
) -> None:
    # Chosen with /access staff-role, it wins over the roles named Trusted.
    chosen = make_role(guild, TRUSTED_ROLE_ID, 'Veterans', position=2)
    guild.roles = [
        *guild.roles,
        chosen,
        make_role(guild, TRUSTED_ROLE_ID + 50, 'Trusted', position=2),
        make_role(guild, TRUSTED_ROLE_ID + 51, 'Trusted', position=2),
    ]
    discord_common.use_chosen_staff_roles(
        lambda guild_id: {'trusted': TRUSTED_ROLE_ID} if guild_id == GUILD_ID else {}
    )
    target = make_member(guild, OTHER_MEMBER_ID)

    await type(cog).refer.callback(cog, ctx, target)

    assert target.roles == [chosen]


# Referrals: who may refer, how many a day, and the record of each

# Not a whole second, as time.time() never is. (NOW is the rank updates' clock.)
REFERRAL_NOW = 1_800_000_000.25
TRUSTED_ROLE_NOT_TAKEN = (
    "I can't take the trusted role: it must be below my highest role, and I need "
    'the Manage Roles permission.'
)


@pytest.fixture
def clock(handles: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """It is REFERRAL_NOW, for the cog."""
    monkeypatch.setattr(handles.time, 'time', lambda: REFERRAL_NOW)


@pytest.fixture
def trusted(guild: MagicMock, clock: None) -> discord.Role:
    """The server's trusted role, by its default name; and it is REFERRAL_NOW."""
    role = make_role(guild, TRUSTED_ROLE_ID, 'Trusted', position=2)
    guild.roles = [*guild.roles, role]
    return role


@pytest.fixture
def purgatory(guild: MagicMock) -> discord.Role:
    role = make_role(guild, PURGATORY_ROLE_ID, 'Purgatory', position=2)
    guild.roles = [*guild.roles, role]
    return role


def stand_in_access(
    staff_channel: int | None = STAFF_CHANNEL_ID, *, broken: bool = False
) -> MagicMock:
    """An access service whose server has ``staff_channel``, and whose staff
    are those with TLE's roles.
    """
    access = MagicMock()
    access.guild_access.return_value = GuildAccess(
        staff_channel=staff_channel, broken=broken
    )
    access.asker.side_effect = lambda member: Asker(
        manage_guild=member.guild_permissions.manage_guild,
        admin_role=discord_common.has_staff_role(member, 'admin'),
        moderator_role=discord_common.has_staff_role(member, 'moderator'),
        trusted_role=discord_common.has_staff_role(member, 'trusted'),
    )
    return access


@pytest.fixture
def staff_channel(guild: MagicMock, bot: MagicMock) -> MagicMock:
    """The server's staff channel, where the bot may post."""
    channel = MagicMock(spec=discord.TextChannel, id=STAFF_CHANNEL_ID)
    channel.permissions_for.return_value = discord.Permissions(
        send_messages=True, embed_links=True
    )
    channel.send = AsyncMock()
    guild.get_channel.side_effect = {STAFF_CHANNEL_ID: channel}.get
    bot.access = stand_in_access()
    return channel


async def refer(cog: Any, ctx: MagicMock, target: MagicMock) -> None:
    await type(cog).refer.callback(cog, ctx, target)


def staff_post(channel: MagicMock) -> str:
    """The one post in the staff channel, which pings nobody."""
    channel.send.assert_awaited_once()
    sent = channel.send.await_args
    mentions = sent.kwargs['allowed_mentions']
    assert not (
        mentions.everyone or mentions.users or mentions.roles or mentions.replied_user
    )
    return sent.kwargs['embed'].description


async def test_handle_refer_refuses_a_referrer_in_purgatory(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    user_db: UserDbConn,
) -> None:
    # Put in purgatory, they kept the trusted role.
    member.roles = [trusted, purgatory]
    target = make_member(ctx.guild, OTHER_MEMBER_ID)

    with pytest.raises(handles.HandleCogError) as raised:
        await refer(cog, ctx, target)

    assert str(raised.value) == "You're in purgatory, so you can't refer anyone."
    target.add_roles.assert_not_awaited()
    assert await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID) == []


async def test_handle_refer_refuses_a_bot(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(ctx.guild, OTHER_MEMBER_ID)
    target.bot = True

    with pytest.raises(handles.HandleCogError) as raised:
        await refer(cog, ctx, target)

    assert str(raised.value) == "Bots can't be made trusted."
    target.add_roles.assert_not_awaited()
    assert await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID) == []


@pytest.mark.parametrize('with_access', [True, False])
async def test_the_fourth_referral_in_a_day_is_refused_even_after_a_reload(
    handles: ModuleType,
    bot: MagicMock,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    with_access: bool,
) -> None:
    member.roles = [trusted]
    if with_access:
        bot.access = stand_in_access(None)
    for offset in range(3):
        await refer(cog, ctx, make_member(ctx.guild, OTHER_MEMBER_ID + 10 + offset))
    fourth = make_member(ctx.guild, OTHER_MEMBER_ID)
    refused = (
        "You've made 3 members trusted in the last 24 hours. You can refer again "
        # 24 hours after the first, rounded up: the place is free only then.
        '<t:1800086401:R>.'
    )

    with pytest.raises(handles.HandleCogError) as raised:
        await refer(cog, ctx, fourth)
    assert str(raised.value) == refused

    # The limit counts what the database keeps, so a reloaded cog holds it.
    reloaded = handles.Handles(bot)
    with pytest.raises(handles.HandleCogError) as raised:
        await refer(reloaded, ctx, fourth)
    assert str(raised.value) == refused
    assert fourth.roles == []


@pytest.mark.parametrize(
    ('staff', 'with_access'),
    [
        ('Moderator', True),
        ('Admin', True),
        ('Moderator', False),
        ('Admin', False),
        ('manage_guild', True),
        ('manage_guild', False),
    ],
)
async def test_moderators_and_admins_may_refer_more_than_3_a_day(
    bot: MagicMock,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    trusted: discord.Role,
    staff: str,
    with_access: bool,
) -> None:
    if staff == 'manage_guild':
        member.guild_permissions = discord.Permissions(manage_guild=True)
    else:
        member.roles = [make_role(guild, TRUSTED_ROLE_ID + 7, staff, position=3)]
    if with_access:
        bot.access = stand_in_access(None)
    targets = [make_member(guild, OTHER_MEMBER_ID + 10 + n) for n in range(5)]

    for target in targets:
        await refer(cog, ctx, target)

    assert all(target.roles == [trusted] for target in targets)
    # Still kept, so moderators can see them.
    assert len(await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID)) == 5


async def test_a_referral_defers_before_its_slow_steps(
    cog: Any,
    ctx: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
) -> None:
    steps: list[str] = []
    ctx.defer.side_effect = lambda *args, **kwargs: steps.append('defer')
    staff_channel.send.side_effect = lambda *args, **kwargs: steps.append('post')
    target = make_member(ctx.guild, OTHER_MEMBER_ID)
    target.add_roles.side_effect = lambda *roles, reason=None: steps.append('role')

    await refer(cog, ctx, target)

    # Every refusal comes before the defer, so the error handler's private
    # answer stays private on slash.
    assert steps == ['role', 'defer', 'post']


async def test_a_refused_referral_isnt_deferred(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
) -> None:
    member.roles = [trusted]
    for n in range(3):
        await refer(cog, ctx, make_member(ctx.guild, OTHER_MEMBER_ID + 10 + n))
    ctx.defer.reset_mock()

    with pytest.raises(handles.HandleCogError):
        await refer(cog, ctx, make_member(ctx.guild, OTHER_MEMBER_ID))

    ctx.defer.assert_not_awaited()


async def test_a_referral_is_kept_logged_and_posted_in_the_staff_channel(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    member.roles = [trusted]
    target = make_member(ctx.guild, OTHER_MEMBER_ID)

    with caplog.at_level(logging.INFO):
        await refer(cog, ctx, target)

    assert target.roles == [trusted]
    assert await user_db.referrals.referrals_of(GUILD_ID, OTHER_MEMBER_ID) == [
        Referral(MEMBER_ID, OTHER_MEMBER_ID, REFERRAL_NOW)
    ]
    assert any(
        record.levelno == logging.INFO
        and f'{MEMBER_ID} made {OTHER_MEMBER_ID} trusted' in record.getMessage()
        for record in caplog.records
    )
    assert staff_post(staff_channel) == (
        f'{member.mention} made {target.mention} trusted with `handle refer`.'
    )
    # The bot's own permissions there.
    staff_channel.permissions_for.assert_called_with(ctx.guild.me)
    assert replies(ctx) == [
        f'{target.mention} is now trusted, referred by {member.mention}.'
    ]


@pytest.mark.parametrize(
    'access',
    [None, stand_in_access(None), stand_in_access(broken=True)],
    ids=['no access service', 'no staff channel', 'broken settings'],
)
async def test_without_a_staff_channel_a_referral_is_kept_all_the_same(
    bot: MagicMock,
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
    access: MagicMock | None,
) -> None:
    channel = MagicMock(spec=discord.TextChannel, id=STAFF_CHANNEL_ID)
    channel.send = AsyncMock()
    guild.get_channel.side_effect = {STAFF_CHANNEL_ID: channel}.get
    if access is not None:
        bot.access = access
    target = make_member(guild, OTHER_MEMBER_ID)

    await refer(cog, ctx, target)

    assert target.roles == [trusted]
    assert len(await user_db.referrals.referrals_of(GUILD_ID, OTHER_MEMBER_ID)) == 1
    channel.send.assert_not_awaited()


async def test_a_moderators_referrals_are_posted_and_logged_too(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    staff_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    member.roles = [make_role(guild, TRUSTED_ROLE_ID + 7, 'Moderator', position=3)]
    targets = [make_member(guild, OTHER_MEMBER_ID + 10 + n) for n in range(4)]

    with caplog.at_level(logging.INFO):
        for target in targets:
            await refer(cog, ctx, target)

    assert staff_channel.send.await_count == 4
    logged = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and 'trusted.' in record.getMessage()
    ]
    assert len(logged) == 4


async def test_a_forum_staff_channel_gets_no_post_and_a_warning(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    staff_channel: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A forum takes no messages: only threads of its own.
    forum = MagicMock(spec=discord.ForumChannel, id=STAFF_CHANNEL_ID)
    forum.permissions_for.return_value = discord.Permissions(
        send_messages=True, embed_links=True
    )
    guild.get_channel.side_effect = {STAFF_CHANNEL_ID: forum}.get
    target = make_member(guild, OTHER_MEMBER_ID)

    await refer(cog, ctx, target)

    assert target.roles == [trusted]
    assert [record.getMessage() for record in warned(caplog)] == [
        f"Can't post in the staff channel {STAFF_CHANNEL_ID} of guild {GUILD_ID}: "
        "it doesn't take messages."
    ]


async def test_a_staff_channel_that_is_gone_gets_no_post(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
) -> None:
    guild.get_channel.side_effect = {}.get
    target = make_member(guild, OTHER_MEMBER_ID)

    await refer(cog, ctx, target)

    assert target.roles == [trusted]
    staff_channel.send.assert_not_awaited()


@pytest.mark.parametrize(
    'permissions',
    [discord.Permissions(send_messages=True), discord.Permissions(embed_links=True)],
)
async def test_a_staff_channel_the_bot_cant_post_in_is_left_out_with_a_warning(
    cog: Any,
    ctx: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
    permissions: discord.Permissions,
) -> None:
    staff_channel.permissions_for.return_value = permissions
    target = make_member(ctx.guild, OTHER_MEMBER_ID)

    await refer(cog, ctx, target)

    staff_channel.send.assert_not_awaited()
    staff_channel.permissions_for.assert_called_with(ctx.guild.me)
    assert target.roles == [trusted]
    assert [record.getMessage() for record in warned(caplog)] == [
        f"Can't post in the staff channel {STAFF_CHANNEL_ID} of guild {GUILD_ID}."
    ]


async def test_staff_hear_of_a_referral_whose_reply_fails(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
) -> None:
    ctx.send.side_effect = discord.HTTPException(
        MagicMock(status=500, reason='Server Error'), 'boom'
    )
    target = make_member(ctx.guild, OTHER_MEMBER_ID)

    with pytest.raises(discord.HTTPException):
        await refer(cog, ctx, target)

    assert staff_post(staff_channel) == (
        f'{member.mention} made {target.mention} trusted with `handle refer`.'
    )


async def test_a_failed_post_is_logged_and_the_referral_stands(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    staff_channel.send.side_effect = discord.HTTPException(
        MagicMock(status=500, reason='Server Error'), 'boom'
    )
    target = make_member(ctx.guild, OTHER_MEMBER_ID)

    await refer(cog, ctx, target)

    assert target.roles == [trusted]
    assert len(await user_db.referrals.referrals_of(GUILD_ID, OTHER_MEMBER_ID)) == 1
    assert replies(ctx) == [
        f'{target.mention} is now trusted, referred by {member.mention}.'
    ]
    assert len(warned(caplog)) == 1
    assert (
        warned(caplog)[0]
        .getMessage()
        .startswith(f'Could not post in the staff channel of guild {GUILD_ID}:')
    )


@pytest.mark.parametrize(
    'error',
    [
        discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'Missing'),
        discord.HTTPException(MagicMock(status=500, reason='Server Error'), 'boom'),
    ],
    ids=['refused', 'failed'],
)
async def test_a_referral_that_gives_no_role_doesnt_count(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    error: discord.HTTPException,
) -> None:
    member.roles = [trusted]
    target = make_member(ctx.guild, OTHER_MEMBER_ID)
    target.add_roles.side_effect = error

    for _ in range(4):
        with pytest.raises(handles.HandleCogError):
            await refer(cog, ctx, target)

    assert await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID) == []
    staff_channel.send.assert_not_awaited()
    # The limit was never reached: three more may still be made trusted.
    for n in range(3):
        await refer(cog, ctx, make_member(ctx.guild, OTHER_MEMBER_ID + 10 + n))
    assert len(await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID)) == 3


@pytest.mark.parametrize('already', ['trusted', 'in purgatory'])
async def test_a_member_who_cant_be_made_trusted_doesnt_count(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    trusted: discord.Role,
    purgatory: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    already: str,
) -> None:
    member.roles = [trusted]
    role = trusted if already == 'trusted' else purgatory
    target = make_member(ctx.guild, OTHER_MEMBER_ID, role)

    for _ in range(4):
        await refer(cog, ctx, target)

    assert await user_db.referrals.referrals_by(GUILD_ID, MEMBER_ID) == []
    staff_channel.send.assert_not_awaited()
    target.add_roles.assert_not_awaited()


async def referred(
    user_db: UserDbConn, referrer: int, target: int, *, ago: float
) -> None:
    claim = await user_db.referrals.claim_referral(
        GUILD_ID, referrer, target, now=REFERRAL_NOW - ago, cap=None
    )
    assert claim.referral_id is not None


def when(ago: float) -> str:
    return f'<t:{int(REFERRAL_NOW - ago)}:R>'


async def test_handle_untrust_takes_the_role_and_lists_the_referrals(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    staff_channel: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID, trusted)
    still = make_member(guild, OTHER_MEMBER_ID + 10, trusted)
    dropped = make_member(guild, OTHER_MEMBER_ID + 11)
    gone = OTHER_MEMBER_ID + 12  # has left the server
    await referred(user_db, THIRD_MEMBER_ID, OTHER_MEMBER_ID, ago=400)
    await referred(user_db, OTHER_MEMBER_ID, still.id, ago=300)
    await referred(user_db, OTHER_MEMBER_ID, dropped.id, ago=200)
    await referred(user_db, OTHER_MEMBER_ID, gone, ago=100)

    with caplog.at_level(logging.INFO):
        await type(cog).untrust.callback(cog, ctx, target)

    assert target.roles == []
    # Those they referred keep the role.
    assert still.roles == [trusted]
    assert replies(ctx) == [
        f'{target.mention} is no longer trusted.\n'
        f'Made trusted by <@{THIRD_MEMBER_ID}> {when(400)}.\n'
        '\n'
        'They have referred 3:\n'
        f'- <@{gone}> {when(100)}, has left the server\n'
        f'- <@{dropped.id}> {when(200)}, no longer trusted\n'
        f'- <@{still.id}> {when(300)}, still trusted'
    ]
    # In the log file alone: a warning would reach the bot-wide log channel.
    assert any(
        record.levelno == logging.INFO
        and f'{MEMBER_ID} took the trusted role from {OTHER_MEMBER_ID}'
        in record.getMessage()
        for record in caplog.records
    )
    assert warned(caplog) == []
    # It is used in the staff channel alone, so it posts nothing more there.
    staff_channel.send.assert_not_awaited()


async def test_handle_untrust_of_a_member_who_isnt_trusted_still_lists(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID)

    await type(cog).untrust.callback(cog, ctx, target)

    target.remove_roles.assert_not_awaited()
    assert replies(ctx) == [
        f"{target.mention} isn't trusted.\n"
        'No referral made them trusted.\n'
        '\n'
        'They have referred nobody.'
    ]


async def test_a_trusted_member_with_no_referral_got_the_role_another_way(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID, trusted)

    await type(cog).referrals.callback(cog, ctx, target)

    assert replies(ctx) == [
        f'{target.mention} is trusted.\n'
        'No referral made them trusted: they got the role another way, or before '
        'referrals were kept.\n'
        '\n'
        'They have referred nobody.'
    ]


async def test_handle_untrust_of_a_member_no_referral_made_trusted(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID, trusted)

    await type(cog).untrust.callback(cog, ctx, target)

    assert target.roles == []
    assert replies(ctx) == [
        f'{target.mention} is no longer trusted.\n'
        'No referral made them trusted: they got the role another way, or before '
        'referrals were kept.\n'
        '\n'
        'They have referred nobody.'
    ]


@pytest.mark.parametrize('command', ['referrals', 'untrust'])
async def test_someone_who_left_with_no_referral_is_said_to_have_none(
    cog: Any,
    ctx: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
    command: str,
) -> None:
    gone = MagicMock(spec=discord.User, id=OTHER_MEMBER_ID)

    await getattr(type(cog), command).callback(cog, ctx, gone)

    assert replies(ctx) == [
        f"<@{OTHER_MEMBER_ID}> isn't in the server.\n"
        'No referral made them trusted.\n'
        '\n'
        'They have referred nobody.'
    ]


@pytest.mark.parametrize('command', ['referrals', 'untrust'])
async def test_the_referrals_of_someone_who_left_are_still_listed(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
    command: str,
) -> None:
    # Banned, say, after making an account of theirs trusted.
    gone = MagicMock(spec=discord.User, id=OTHER_MEMBER_ID)
    alt = make_member(guild, OTHER_MEMBER_ID + 10, trusted)
    await referred(user_db, THIRD_MEMBER_ID, OTHER_MEMBER_ID, ago=400)
    await referred(user_db, OTHER_MEMBER_ID, alt.id, ago=300)

    await getattr(type(cog), command).callback(cog, ctx, gone)

    assert replies(ctx) == [
        f"<@{OTHER_MEMBER_ID}> isn't in the server.\n"
        f'Made trusted by <@{THIRD_MEMBER_ID}> {when(400)}.\n'
        '\n'
        'They have referred 1:\n'
        f'- <@{alt.id}> {when(300)}, still trusted'
    ]
    assert alt.roles == [trusted]


@pytest.mark.parametrize(
    ('error', 'text'),
    [
        (
            discord.Forbidden(MagicMock(status=403, reason='Forbidden'), 'Missing'),
            TRUSTED_ROLE_NOT_TAKEN,
        ),
        (
            discord.HTTPException(MagicMock(status=500, reason='Error'), 'boom'),
            'Something went wrong while taking the trusted role. Try again later.',
        ),
    ],
    ids=['refused', 'failed'],
)
async def test_handle_untrust_that_discord_refuses_says_why(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    error: discord.HTTPException,
    text: str,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID, trusted)
    target.remove_roles.side_effect = error

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).untrust.callback(cog, ctx, target)

    assert str(raised.value) == text
    ctx.send.assert_not_awaited()


@pytest.mark.parametrize('level', ['Admin', 'Moderator', 'Purgatory'])
async def test_handle_untrust_wont_take_a_trusted_role_that_is_also_a_staff_role(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    clock: None,
    level: str,
) -> None:
    # The trusted role an admin chose is the one .env names for another level.
    chosen = make_role(guild, TRUSTED_ROLE_ID, level, position=2)
    guild.roles = [*guild.roles, chosen]
    discord_common.use_chosen_staff_roles(
        lambda guild_id: {'trusted': TRUSTED_ROLE_ID} if guild_id == GUILD_ID else {}
    )
    target = make_member(guild, OTHER_MEMBER_ID, chosen)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).untrust.callback(cog, ctx, target)

    assert str(raised.value) == (
        "I won't take the trusted role: the bot uses it to decide what members may "
        'do. Ask an admin to fix the role.'
    )
    target.remove_roles.assert_not_awaited()
    assert target.roles == [chosen]


async def test_handle_untrust_wont_take_a_role_above_its_own(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    clock: None,
) -> None:
    high = make_role(guild, TRUSTED_ROLE_ID, 'Trusted', position=BOT_POSITION + 1)
    guild.roles = [*guild.roles, high]
    target = make_member(guild, OTHER_MEMBER_ID, high)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog).untrust.callback(cog, ctx, target)

    assert str(raised.value) == TRUSTED_ROLE_NOT_TAKEN
    target.remove_roles.assert_not_awaited()


async def test_handle_referrals_lists_both_ways_and_takes_nothing(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID, trusted)
    still = make_member(guild, OTHER_MEMBER_ID + 10, trusted)
    # Made trusted twice, after losing the role: the latest counts.
    await referred(user_db, THIRD_MEMBER_ID + 1, OTHER_MEMBER_ID, ago=900)
    await referred(user_db, THIRD_MEMBER_ID, OTHER_MEMBER_ID, ago=400)
    await referred(user_db, OTHER_MEMBER_ID, still.id, ago=300)

    await type(cog).referrals.callback(cog, ctx, target)

    assert target.roles == [trusted]
    assert replies(ctx) == [
        f'{target.mention} is trusted.\n'
        f'Made trusted by <@{THIRD_MEMBER_ID}> {when(400)}.\n'
        '\n'
        'They have referred 1:\n'
        f'- <@{still.id}> {when(300)}, still trusted'
    ]


async def test_handle_referrals_of_a_member_who_isnt_trusted(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID)

    await type(cog).referrals.callback(cog, ctx, target)

    assert replies(ctx) == [
        f"{target.mention} isn't trusted.\n"
        'No referral made them trusted.\n'
        '\n'
        'They have referred nobody.'
    ]


async def test_handle_referrals_turns_pages_of_15(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    trusted: discord.Role,
    user_db: UserDbConn,
) -> None:
    target = make_member(guild, OTHER_MEMBER_ID)
    for n in range(16):
        await referred(user_db, OTHER_MEMBER_ID, OTHER_MEMBER_ID + 10 + n, ago=n + 1)

    await type(cog).referrals.callback(cog, ctx, target)

    sent = ctx.send.await_args
    embed = sent.kwargs['embed']
    assert embed.footer.text == 'Page 1 / 2'
    lines = embed.description.split('\n')
    assert lines[3] == 'They have referred 16:'
    assert len(lines) == 4 + 15
    pages = sent.kwargs['view'].pages
    assert len(pages[1][1].description.split('\n')) == 4 + 1


# Which members are active: the status task and /_updatestatus

# Members of the status tests, apart from those of the other tests.
STATUS_MEMBER_IDS = range(1_200_000_000_000_002_000, 1_200_000_000_000_002_100)


async def status_task(cog: Any, bot: MagicMock, guilds: list[MagicMock]) -> None:
    """Run the task that marks who left or came back, as it does every 6 hours."""
    bot.guilds = guilds
    await type(cog)._set_ex_users_inactive_task.func(cog, None)


async def linked_here(
    user_db: UserDbConn, guild: MagicMock, count: int, *, present: int
) -> list[int]:
    """``count`` members with a handle in ``guild``, the first ``present`` of
    them still in it; their ids.
    """
    ids = list(STATUS_MEMBER_IDS[:count])
    for index, member_id in enumerate(ids):
        await user_db.handles.set_handle(member_id, guild.id, f'Status_{index}')
        if index < present:
            make_member(guild, member_id)
    guild.members = list(guild._members.values())
    return ids


async def active_ids(user_db: UserDbConn, guild_id: int = GUILD_ID) -> list[int]:
    return sorted(
        user_id for user_id, _ in await user_db.handles.get_handles_for_guild(guild_id)
    )


async def test_the_status_task_marks_who_left_inactive_and_who_came_back_active(
    cog: Any, bot: MagicMock, guild: MagicMock, user_db: UserDbConn
) -> None:
    stayed, came_back, left = await linked_here(user_db, guild, 3, present=2)
    # Back while the bot was offline, so no join marked them active.
    await user_db.handles.set_inactive([(GUILD_ID, came_back)])

    await status_task(cog, bot, [guild])

    assert await active_ids(user_db) == [stayed, came_back]


@pytest.mark.parametrize('trouble', ['unavailable', 'partly loaded'])
async def test_the_status_task_leaves_a_server_it_cannot_see_whole(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
    trouble: str,
) -> None:
    # Its members seem gone, though they are there.
    ids = await linked_here(user_db, guild, 3, present=0)
    if trouble == 'unavailable':
        guild.unavailable = True
    else:
        guild.chunked = False
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await status_task(cog, bot, [guild])

    assert await active_ids(user_db) == ids
    problem = {
        'unavailable': 'the server is unavailable',
        'partly loaded': "its member list hasn't fully loaded",
    }[trouble]
    assert records(caplog, cog) == [
        (
            logging.INFO,
            f'Handle status of server Test Server ({GUILD_ID}) not updated: {problem}.',
            False,
        )
    ]


async def test_the_status_task_refuses_a_change_too_large_to_trust(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = await linked_here(user_db, guild, 12, present=1)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await status_task(cog, bot, [guild])

    assert await active_ids(user_db) == ids
    assert records(caplog, cog) == [
        (
            logging.WARNING,
            f'Handle status of server Test Server ({GUILD_ID}) not updated: 11 of '
            'its 12 active handles would be marked inactive at once. If those '
            'members really left, use /_updatestatus force:true there.',
            False,
        )
    ]


async def test_one_server_s_failure_leaves_the_status_of_the_others_updated(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await linked_here(user_db, guild, 1, present=1)
    other = other_guild()
    other.members = []
    await user_db.handles.set_handle(OTHER_MEMBER_ID, OTHER_GUILD_ID, 'Left_Other')
    mark = user_db.handles.mark_active_members

    async def failing_here(guild_id: int, *args: Any, **kwargs: Any) -> Any:
        if guild_id == GUILD_ID:
            raise RuntimeError('boom')
        return await mark(guild_id, *args, **kwargs)

    monkeypatch.setattr(user_db.handles, 'mark_active_members', failing_here)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await status_task(cog, bot, [guild, other])

    assert await active_ids(user_db, OTHER_GUILD_ID) == []
    assert records(caplog, cog) == [
        (
            logging.ERROR,
            f'Handle status of server Test Server ({GUILD_ID}) not updated',
            True,
        ),
        (
            logging.INFO,
            f'Handle status of server Other Server ({OTHER_GUILD_ID}): 0 marked '
            'active again, 1 marked inactive.',
            False,
        ),
    ]


@pytest.mark.parametrize(
    ('trouble', 'problem'),
    [
        ('unavailable', 'the server is unavailable'),
        ('partly loaded', "its member list hasn't fully loaded"),
    ],
)
async def test_updatestatus_refuses_while_the_member_list_is_not_whole(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    trouble: str,
    problem: str,
) -> None:
    ids = await linked_here(user_db, ctx.guild, 3, present=0)
    if trouble == 'unavailable':
        ctx.guild.unavailable = True
    else:
        ctx.guild.chunked = False

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog)._updatestatus.callback(cog, ctx, force=True)

    assert str(raised.value) == (
        f"I can't update the handles' status now: {problem}. Try again in a few "
        'minutes.'
    )
    assert await active_ids(user_db) == ids


async def test_updatestatus_refuses_a_large_change_unless_forced(
    handles: ModuleType, cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    ids = await linked_here(user_db, ctx.guild, 12, present=1)

    with pytest.raises(handles.HandleCogError) as raised:
        await type(cog)._updatestatus.callback(cog, ctx)

    assert str(raised.value) == (
        '11 of the 12 linked handles here would be marked inactive. If those '
        'members really left, use `/_updatestatus force:true`.'
    )
    assert await active_ids(user_db) == ids

    await type(cog)._updatestatus.callback(cog, ctx, force=True)

    assert await active_ids(user_db) == ids[:1]
    assert replies(ctx) == [
        'Marked 1 member with a linked handle as active, and 11 who left as inactive.'
    ]


async def test_updatestatus_says_how_many_came_back(
    cog: Any, ctx: MagicMock, user_db: UserDbConn
) -> None:
    stayed, came_back, _ = await linked_here(user_db, ctx.guild, 3, present=2)
    await user_db.handles.set_inactive([(GUILD_ID, came_back)])

    await type(cog)._updatestatus.callback(cog, ctx)

    assert await active_ids(user_db) == [stayed, came_back]
    assert replies(ctx) == [
        'Marked 2 members with a linked handle as active (1 of them again), and 1 '
        'who left as inactive.'
    ]


# Renamed handles


def sent_embed(ctx: MagicMock) -> discord.Embed:
    ctx.send.assert_awaited_once()
    return ctx.send.await_args.kwargs['embed']


async def test_unmagic_all_renames_each_handle_on_its_own_and_sums_up(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = iter(STATUS_MEMBER_IDS)
    linked = {}
    for handle in ['A_renamed', 'B_taken', 'C_holder', 'D_gone', 'E_same', 'G_error']:
        member = make_member(guild, next(ids))
        await user_db.handles.set_handle(member.id, GUILD_ID, handle)
        linked[handle] = member.id
    # Left the server, but its handle is still active.
    linked['F_left'] = next(ids)
    await user_db.handles.set_handle(linked['F_left'], GUILD_ID, 'F_left')
    codeforces = CodeforcesUsers(
        {},
        gone={'D_gone'},
        renamed={
            'A_renamed': 'A_new',
            'B_taken': 'C_holder',
            'F_left': 'F_new',
            'G_error': 'G_new',
        },
    )
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    rename = user_db.handles.rename_handle

    async def failing_for_g(user_id: int, guild_id: int, old: str, new: str) -> bool:
        if old == 'G_error':
            raise RuntimeError('boom')
        return await rename(user_id, guild_id, old, new)

    monkeypatch.setattr(user_db.handles, 'rename_handle', failing_for_g)

    await type(cog).unmagic_all.callback(cog, ctx)

    embed = sent_embed(ctx)
    assert embed.color == discord_common.embed_alert('').color
    assert embed.description == (
        'Changed 2, skipped 1, failed 2.\n'
        '\n'
        '**Failed**\n'
        '`D_gone`: Codeforces has no account by it\n'
        '`G_error` \N{RIGHTWARDS ARROW} `G_new`: something went wrong\n'
        '\n'
        '**Skipped**\n'
        '`B_taken` \N{RIGHTWARDS ARROW} `C_holder`: another member here has linked '
        'it\n'
        '\n'
        '**Changed**\n'
        '`A_renamed` \N{RIGHTWARDS ARROW} `A_new`\n'
        '`F_left` \N{RIGHTWARDS ARROW} `F_new`'
    )
    assert {
        handle: await user_db.handles.get_handle(user_id, GUILD_ID)
        for handle, user_id in linked.items()
    } == {
        'A_renamed': 'A_new',
        'B_taken': 'B_taken',
        'C_holder': 'C_holder',
        'D_gone': 'D_gone',
        'E_same': 'E_same',
        'F_left': 'F_new',
        'G_error': 'G_error',
    }
    assert await user_db.handles.fetch_cf_user('A_new') is not None
    errors = [record for record in caplog.records if record.exc_info is not None]
    assert [record.getMessage() for record in errors] == [
        f'Handle G_error of member {linked["G_error"]} in server {GUILD_ID} not '
        'renamed to G_new'
    ]


async def test_unmagic_renames_a_handle_whose_rank_role_cannot_be_given(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same account: no rank role holds the rename back.
    await link(user_db)
    codeforces = CodeforcesUsers({HANDLE: 1700}, renamed={HANDLE: 'Fake_Coder_2'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)

    await type(cog).unmagic.callback(cog, ctx)

    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) == 'Fake_Coder_2'
    embed = sent_embed(ctx)
    assert embed.color == discord_common.embed_success('').color
    assert embed.description == (
        'Changed 1, skipped 0, failed 0.\n'
        '\n'
        '**Changed**\n'
        '`Fake_Coder` \N{RIGHTWARDS ARROW} `Fake_Coder_2` (rank role not given: '
        'This server has no role for rank Expert: create one named `Expert`, or '
        'ask an admin to choose one with `/access role expert`.)'
    )


async def test_unmagic_gives_the_renamed_member_their_rank_role(
    cog: Any,
    ctx: MagicMock,
    member: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roles = rank_roles(guild, 'Expert')
    await link(user_db)
    codeforces = CodeforcesUsers({HANDLE: 1700}, renamed={HANDLE: 'Fake_Coder_2'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)

    await type(cog).unmagic.callback(cog, ctx)

    assert member.roles == [roles['Expert']]
    assert replies(ctx) == [
        'Changed 1, skipped 0, failed 0.\n'
        '\n'
        '**Changed**\n'
        '`Fake_Coder` \N{RIGHTWARDS ARROW} `Fake_Coder_2`'
    ]


def test_a_long_summary_is_cut_to_fit_and_says_how_many_were_left_out(
    handles: ModuleType,
) -> None:
    lines = ['head', '', '**Changed**', 'a' * 10, 'b' * 10, 'c' * 10]

    assert handles._fit(lines, 49) == (
        'head\n\n**Changed**\naaaaaaaaaa\n\N{HORIZONTAL ELLIPSIS}and 2 more'
    )
    # No heading is left with nothing under it.
    assert handles._fit(lines, 39) == 'head\n\N{HORIZONTAL ELLIPSIS}and 3 more'
    assert handles._fit(lines, 50) == '\n'.join(lines)


def test_a_long_summary_keeps_the_handles_that_need_a_look(
    handles: ModuleType,
) -> None:
    # A New Year's worth of renames, and one that failed.
    renames = handles._Renames(
        changed=[f'`old_{n:03}` \N{RIGHTWARDS ARROW} `new_{n:03}`' for n in range(300)],
        failed=['`gone`: Codeforces has no account by it'],
    )

    text = renames.embed().description

    assert len(text) <= 4096
    assert text.startswith(
        'Changed 300, skipped 0, failed 1.\n'
        '\n'
        '**Failed**\n'
        '`gone`: Codeforces has no account by it\n'
        '\n'
        '**Changed**\n'
        '`old_000`'
    )
    kept = text.count('\N{RIGHTWARDS ARROW}')
    assert text.endswith(f'\N{HORIZONTAL ELLIPSIS}and {300 - kept} more')


async def test_a_rank_update_leaves_a_renamed_handle_another_member_has(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    roles = rank_roles(guild, 'Expert')
    members = await linked_members(user_db, guild, ['Alice_E'])
    # Linked to someone who left, and so not updated.
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, 'Taken_T')
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    codeforces = CodeforcesUsers({'Alice_E': 1700}, renamed={'Alice_E': 'taken_t'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [])

    alice = members['Alice_E']
    assert await user_db.handles.get_handle(alice.id, GUILD_ID) == 'Alice_E'
    assert alice.roles == [roles['Expert']]
    assert records(caplog, cog)[0] == (
        logging.INFO,
        f'Handle Alice_E of member {alice.id} in server Test Server ({GUILD_ID}) '
        'not renamed to taken_t: another member there has linked it.',
        False,
    )


def posted_text(channel: MagicMock) -> str:
    """The text of every embed of the rank changes posted in ``channel``."""
    channel.send.assert_awaited_once()
    return '\n'.join(
        embed.description or '' for embed in channel.send.await_args.kwargs['embeds']
    )


async def test_rank_changes_find_a_member_whatever_the_case_of_their_handle(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
) -> None:
    members = await linked_members(user_db, guild, ['bobby'])
    channel = await rankup_channel(user_db, guild)

    await after_contest(cog, bot, [guild], [change('Bobby', 1500, 1700)])

    assert f'{members["bobby"].mention} [Bobby]' in posted_text(channel)


async def test_rank_changes_find_a_member_whose_handle_was_renamed(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codeforces gives the rating change under the new handle; the update,
    # before the post, saves it.
    rank_roles(guild, 'Expert', 'Specialist')
    members = await linked_members(user_db, guild, ['Carol'])
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    channel = await rankup_channel(user_db, guild)
    codeforces = CodeforcesUsers({'Carol': 1700}, renamed={'Carol': 'CarolNew'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)

    await after_contest(cog, bot, [guild], [change('CarolNew', 1500, 1700)])

    assert f'{members["Carol"].mention} [CarolNew]' in posted_text(channel)


# ;handle list


async def test_handle_list_shows_members_whose_account_is_not_cached(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neither is in the cache: their handles, compared, used to be None.
    await link(user_db)
    make_member(guild, OTHER_MEMBER_ID)
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, 'Another_Coder')
    paginate = AsyncMock()
    monkeypatch.setattr(handles.paginator, 'paginate', paginate)

    await type(cog).list.callback(cog, ctx)

    [(title, embed)] = paginate.await_args.args[1]
    assert title == 'Handles of server members'
    assert embed.description.index('Another_Coder') < embed.description.index(HANDLE)
    assert embed.description.count('N/A') == 2


async def test_handle_list_names_each_country_once_and_cuts_a_long_list(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each page's message repeats the title, and Discord takes 2000 characters.
    await link(user_db)
    await user_db.handles.cache_cf_user(codeforces_user()._replace(country='Peru'))
    paginate = AsyncMock()
    monkeypatch.setattr(handles.paginator, 'paginate', paginate)
    countries = ['Peru'] * 250 + [f'Land{n:03}' for n in range(300)]

    await type(cog).list.callback(cog, ctx, *countries)

    [(title, _)] = paginate.await_args.args[1]
    assert title.startswith('Handles of server members from `Peru`, `Land000`, ')
    assert title.count('`Peru`') == 1
    assert title.endswith(', …')
    assert len(title) <= len('Handles of server members from ') + 1000


async def test_handle_list_skips_an_empty_argument(
    handles: ModuleType,
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await link(user_db)
    await user_db.handles.cache_cf_user(codeforces_user()._replace(country='Peru'))
    paginate = AsyncMock()
    monkeypatch.setattr(handles.paginator, 'paginate', paginate)

    await type(cog).list.callback(cog, ctx, '')

    [(title, _)] = paginate.await_args.args[1]
    assert title == 'Handles of server members'


async def test_a_server_that_only_posts_saves_renamed_handles_before_the_post(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Automatic rank updates off: no rank update saves the new handle.
    members = await linked_members(user_db, guild, ['Carol', 'Dave'])
    channel = await rankup_channel(user_db, guild)
    codeforces = CodeforcesUsers({'Carol': 1700}, renamed={'Carol': 'CarolNew'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)

    await after_contest(
        cog, bot, [guild], [change('CarolNew', 1500, 1700), change('dave', 1500, 1400)]
    )

    carol = members['Carol']
    assert await user_db.handles.get_handle(carol.id, GUILD_ID) == 'CarolNew'
    # Dave was found already, whatever the case: only Carol was looked up.
    assert codeforces.requests == [['Carol']]
    assert f'{carol.mention} [CarolNew]' in posted_text(channel)
    assert carol.roles == []


async def test_a_server_that_does_not_post_looks_nothing_up(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await linked_members(user_db, guild, ['Carol'])
    info = AsyncMock()
    monkeypatch.setattr(cf.user, 'info', info)

    await after_contest(cog, bot, [guild], [change('CarolNew', 1500, 1700)])

    info.assert_not_awaited()


async def test_the_post_goes_on_when_codeforces_fails_to_say_who_was_renamed(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    members = await linked_members(user_db, guild, ['Bobby', 'Carol'])
    channel = await rankup_channel(user_db, guild)
    error = cf.CodeforcesApiError('Codeforces is down')
    monkeypatch.setattr(cf.user, 'info', AsyncMock(side_effect=error))
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await after_contest(cog, bot, [guild], [change('Bobby', 1500, 1700)])

    assert f'{members["Bobby"].mention} [Bobby]' in posted_text(channel)
    assert records(caplog, cog)[0] == (
        logging.INFO,
        f'Renamed handles of server Test Server ({GUILD_ID}) not looked up for '
        f'contest {CONTEST_ID}: {error!r}',
        False,
    )


@pytest.mark.usefixtures('contest')
async def test_roleupdate_publish_goes_on_when_codeforces_fails_to_say_who_was_renamed(
    cog: Any,
    ctx: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    make_rating_change: Callable[..., cf.RatingChange],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The rating changes are in hand: a missed rename costs one line, not all.
    await link(user_db)
    make_member(guild, OTHER_MEMBER_ID)
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, 'OldName')
    error = cf.CodeforcesApiError('Codeforces is down')
    monkeypatch.setattr(cf.user, 'info', AsyncMock(side_effect=error))
    change = make_rating_change(
        contestId=CONTEST_ID, handle=HANDLE, oldRating=1550, newRating=1650
    )
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=[change]))
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))

    _, ranks, _ = ctx.send.await_args.kwargs['embeds']
    assert ranks.description.startswith(f'<@{MEMBER_ID}> [{SHOWN_HANDLE}]')
    assert await user_db.handles.get_handle(OTHER_MEMBER_ID, GUILD_ID) == 'OldName'
    assert records(caplog, cog) == [
        (
            logging.INFO,
            f'Renamed handles of server Test Server ({GUILD_ID}) not looked up for '
            f'contest {CONTEST_ID}: {error!r}',
            False,
        )
    ]


@pytest.mark.usefixtures('contest')
async def test_roleupdate_publish_of_a_contest_finds_a_renamed_member(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    make_rating_change: Callable[..., cf.RatingChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'OldName')
    codeforces = CodeforcesUsers({'OldName': 1650}, renamed={'OldName': 'NewName'})
    monkeypatch.setattr(cf.user, 'info', codeforces.info)
    change = make_rating_change(
        contestId=CONTEST_ID, handle='NewName', oldRating=1550, newRating=1650
    )
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=[change]))

    await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))

    assert await user_db.handles.get_handle(MEMBER_ID, GUILD_ID) == 'NewName'
    _, ranks, _ = ctx.send.await_args.kwargs['embeds']
    assert ranks.description.startswith(f'<@{MEMBER_ID}> [NewName]')


@pytest.mark.usefixtures('contest')
async def test_roleupdate_publish_looks_up_renamed_members_in_their_turn(
    cog: Any,
    ctx: MagicMock,
    user_db: UserDbConn,
    make_rating_change: Callable[..., cf.RatingChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Refused for a long queue, the lookup would be logged and the renamed
    # members left out of the post; the rating changes still count as the
    # command's, so a long queue then refuses the command itself.
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'OldName')
    codeforces = CodeforcesUsers({'OldName': 1650}, renamed={'OldName': 'NewName'})
    counted: dict[str, list[bool]] = {'changes': [], 'renames': []}

    async def info(**kwargs: Any) -> list[cf.User]:
        counted['renames'].append(cf._from_a_command())
        return await codeforces.info(**kwargs)

    change = make_rating_change(
        contestId=CONTEST_ID, handle='NewName', oldRating=1550, newRating=1650
    )

    async def rating_changes(**kwargs: Any) -> list[cf.RatingChange]:
        counted['changes'].append(cf._from_a_command())
        return [change]

    monkeypatch.setattr(cf.user, 'info', info)
    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)

    async def command() -> bool:
        cf.calls_from_command()
        await type(cog).publish.callback(cog, ctx, str(CONTEST_ID))
        return cf._from_a_command()

    assert await asyncio.create_task(command()) is True
    assert counted['changes'] == [True]
    assert counted['renames'] and not any(counted['renames'])
    _, ranks, _ = ctx.send.await_args.kwargs['embeds']
    assert ranks.description.startswith(f'<@{MEMBER_ID}> [NewName]')


# Rank updates missed while the bot was down, or not ready

# When the catch-up runs: an hour after CONTEST was rated.
RATED_AT = 1_700_010_000
NOW = RATED_AT + 60 * 60


@pytest.mark.parametrize('allow_list', ['unlisted', 'listed', 'no list'])
async def test_a_member_who_joins_a_server_left_out_gets_no_rank_role(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    member: MagicMock,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    allow_list: str,
) -> None:
    expert = make_role(guild, EXPERT_ROLE_ID, 'Expert', position=2)
    guild.roles = [*guild.roles, expert]
    await link(user_db)
    await user_db.handles.set_inactive([(GUILD_ID, MEMBER_ID)])  # they had left
    await user_db.rank_updates.enable_auto_role_update(GUILD_ID)
    info = AsyncMock(return_value=[codeforces_user(rating=1700)])
    monkeypatch.setattr(cf.user, 'info', info)
    bot.access = AccessService(bot, allowed_guilds=ALLOW_LISTS[allow_list])

    await cog.on_member_join(member)

    # Back either way: their handle counts again if the server is listed.
    assert await user_db.handles.get_handles_for_guild(GUILD_ID) == [
        (MEMBER_ID, HANDLE)
    ]
    if allow_list == 'unlisted':
        info.assert_not_awaited()
        assert member.roles == []
    else:
        assert member.roles == [expert]


async def records_from(user_db: UserDbConn, started_at: float) -> None:
    """Rank updates recorded from ``started_at``, as if this version was
    installed then.
    """
    await user_db.database.execute(
        'UPDATE rank_update_start SET started_at = ? WHERE id = 1', (started_at,)
    )


def saved_changes(bot: MagicMock, changes: list[cf.RatingChange]) -> None:
    """CONTEST finished, its rating changes ``changes`` saved in TLE's cache."""
    bot.cf_cache = MagicMock()
    bot.cf_cache.contest_cache.get_contests_in_phase.side_effect = lambda phase: (
        [CONTEST] if phase == 'FINISHED' else []
    )
    bot.cf_cache.rating_changes_cache.get_rating_changes_for_contest = AsyncMock(
        side_effect=lambda contest_id: changes if contest_id == CONTEST_ID else []
    )
    bot.cf_cache.rating_changes_cache.get_rating_changes_for_handle = AsyncMock(
        return_value=[None, None]
    )


@pytest.fixture
async def missed(
    bot: MagicMock, guild: MagicMock, user_db: UserDbConn
) -> tuple[MagicMock, MagicMock]:
    """A server that posts rank changes, with Bobby linked, after CONTEST
    was rated while nobody listened; its member and channel.
    """
    await records_from(user_db, RATED_AT - 60)
    members = await linked_members(user_db, guild, ['Bobby'])
    channel = await rankup_channel(user_db, guild)
    saved_changes(bot, [change('Bobby', 1500, 1700)])
    bot.guilds = [guild]
    return members['Bobby'], channel


def event(changes: list[cf.RatingChange]) -> events.RatingChangesUpdate:
    return events.RatingChangesUpdate(contest=CONTEST, rating_changes=changes)


async def test_rating_changes_before_the_bot_is_ready_are_left_to_the_catch_up(
    cog: Any,
    bot: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    bobby, channel = missed
    bot.is_ready.return_value = False

    await type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)]))

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()

    bot.is_ready.return_value = True
    await cog._catch_up(NOW)

    assert f'{bobby.mention} [Bobby]' in posted_text(channel)
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == {GUILD_ID}


async def test_a_contest_is_handled_once_in_each_server(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    _, channel = missed
    other = other_guild()
    other_channel = await rankup_channel(user_db, other)
    bot.guilds = [guild, other]

    await cog._catch_up(NOW)
    await cog._catch_up(NOW)  # its next run
    await type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)]))

    channel.send.assert_awaited_once()
    # Nobody there was rated: handled, with nothing to post.
    other_channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == {
        GUILD_ID,
        OTHER_GUILD_ID,
    }


# ALLOWED_GUILD_IDS: one that leaves the server out, one that lists it, and
# none, which lets the bot work everywhere.
ALLOW_LISTS = {
    'unlisted': frozenset({OTHER_GUILD_ID}),
    'listed': frozenset({GUILD_ID, OTHER_GUILD_ID}),
    'no list': frozenset(),
}


@pytest.mark.parametrize('allow_list', list(ALLOW_LISTS))
async def test_a_server_left_out_gets_no_rank_update(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
    allow_list: str,
) -> None:
    bobby, channel = missed
    other = other_guild()
    await rankup_channel(user_db, other)
    bot.guilds = [guild, other]
    bot.access = AccessService(bot, allowed_guilds=ALLOW_LISTS[allow_list])

    await type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)]))

    claimed = await user_db.rank_updates.rank_update_claims(CONTEST_ID)
    if allow_list == 'unlisted':
        # No post, no role, and unclaimed, for if it is listed again.
        channel.send.assert_not_awaited()
        assert bobby.roles == []
        assert claimed == {OTHER_GUILD_ID}
    else:
        assert f'{bobby.mention} [Bobby]' in posted_text(channel)
        assert claimed == {GUILD_ID, OTHER_GUILD_ID}


async def test_a_server_left_out_never_makes_the_catch_up_read_changes_again(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    # It is never claimed, but the contest is done everywhere else.
    _, channel = missed
    other = other_guild()
    await rankup_channel(user_db, other)
    bot.guilds = [guild, other]
    bot.access = AccessService(bot, allowed_guilds=ALLOW_LISTS['unlisted'])
    read = bot.cf_cache.rating_changes_cache.get_rating_changes_for_contest

    await cog._catch_up(NOW)
    await cog._catch_up(NOW)  # its next run

    read.assert_awaited_once_with(CONTEST_ID)
    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == {OTHER_GUILD_ID}


async def test_the_listener_and_the_catch_up_together_handle_it_once(
    cog: Any, missed: tuple[MagicMock, MagicMock]
) -> None:
    _, channel = missed

    await asyncio.gather(
        type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)])),
        cog._catch_up(NOW),
    )

    channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    ('started_at', 'now'),
    [
        (RATED_AT + 60, NOW),  # rated before this version was installed
        (RATED_AT - 60, RATED_AT + 48 * 60 * 60 + 1),  # rated over 48 hours ago
    ],
    ids=['before the install', 'too long ago'],
)
async def test_the_catch_up_leaves_contests_rated_long_ago_or_before_it(
    cog: Any,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
    started_at: float,
    now: float,
) -> None:
    _, channel = missed
    await records_from(user_db, started_at)

    await cog._catch_up(now)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()


async def test_a_contest_rated_within_48_hours_is_caught_up_on(
    cog: Any, missed: tuple[MagicMock, MagicMock]
) -> None:
    _, channel = missed

    await cog._catch_up(RATED_AT + 48 * 60 * 60)

    channel.send.assert_awaited_once()


async def test_a_server_the_bot_joined_after_the_contest_is_passed_over(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    _, channel = missed
    guild.me.joined_at = dt.datetime.fromtimestamp(RATED_AT + 1, dt.timezone.utc)

    await cog._catch_up(NOW)

    channel.send.assert_not_awaited()
    # Never looked at again.
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == {GUILD_ID}


async def test_one_server_failing_leaves_the_others_handled(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, channel = missed
    broken = other_guild()
    bot.guilds = [broken, guild]
    after_contest = cog._after_contest

    async def failing(server: Any, *args: Any) -> None:
        if server is broken:
            raise RuntimeError('boom')
        await after_contest(server, *args)

    monkeypatch.setattr(cog, '_after_contest', failing)
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await cog._catch_up(NOW)

    channel.send.assert_awaited_once()
    assert (
        logging.ERROR,
        f'Rank update of server Other Server ({OTHER_GUILD_ID}) after contest '
        f'{CONTEST_ID} failed',
        True,
    ) in records(caplog, cog)


async def test_a_contest_whose_changes_cannot_be_read_leaves_the_others(
    cog: Any,
    bot: MagicMock,
    missed: tuple[MagicMock, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, channel = missed
    unreadable = CONTEST._replace(id=CONTEST_ID + 1)
    bot.cf_cache.contest_cache.get_contests_in_phase.side_effect = lambda phase: (
        [unreadable, CONTEST] if phase == 'FINISHED' else []
    )
    read = bot.cf_cache.rating_changes_cache.get_rating_changes_for_contest
    changes = [change('Bobby', 1500, 1700)]

    async def failing(contest_id: int) -> list[cf.RatingChange]:
        if contest_id == unreadable.id:
            raise RuntimeError('boom')
        return changes

    read.side_effect = failing
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await cog._catch_up(NOW)

    channel.send.assert_awaited_once()
    assert (
        logging.ERROR,
        f'Rank update after contest {unreadable.id} not caught up on',
        True,
    ) in records(caplog, cog)


async def test_the_catch_up_does_nothing_without_tles_caches(
    cog: Any, bot: MagicMock
) -> None:
    # As in the boot tests, the bot has none.
    await cog._catch_up(NOW)


async def test_the_cog_listens_to_rating_changes_while_loaded(
    cog: Any, bot: MagicMock
) -> None:
    bot.event_sys = events.EventSystem()

    await cog.cog_load()
    assert bot.event_sys.listeners_by_event[events.RatingChangesUpdate] == {
        cog._on_rating_changes
    }

    await cog.cog_unload()
    assert bot.event_sys.listeners_by_event[events.RatingChangesUpdate] == set()


async def test_once_ready_the_catch_up_starts_once(cog: Any, bot: MagicMock) -> None:
    bot.guilds = []  # without TLE's caches, its runs do nothing
    try:
        await cog.on_ready()
        task = cog._catch_up_task
        first = task.asyncio_task
        await cog.on_ready()  # after a reconnect

        assert task.running
        assert task.asyncio_task is first
    finally:
        await cog.cog_unload()
    assert not cog._catch_up_task.running


@pytest.mark.parametrize('trouble', ['unavailable', 'partly loaded'])
async def test_a_server_not_fully_known_is_left_to_a_later_catch_up(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
    trouble: str,
) -> None:
    # Its members aren't all known: a claim now would leave some out for good.
    bobby, channel = missed
    if trouble == 'unavailable':
        guild.unavailable = True
    else:
        guild.chunked = False

    await cog._catch_up(NOW)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()

    guild.unavailable, guild.chunked = False, True
    await cog._catch_up(NOW)

    assert f'{bobby.mention} [Bobby]' in posted_text(channel)


async def test_a_member_list_that_never_loads_holds_the_update_back_30_minutes(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # discord.py's count of a server's members can stay wrong for good. Another
    # server, unavailable, keeps the contest open to later runs.
    bobby, channel = missed
    guild.chunked = False
    away = other_guild()
    away.unavailable = True
    bot.guilds = [guild, away]
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await cog._catch_up(NOW)  # first found loading
    await cog._catch_up(NOW + 30 * 60 - 1)
    channel.send.assert_not_awaited()

    for later in (NOW + 30 * 60, NOW + 40 * 60, NOW + 50 * 60):
        await cog._catch_up(later)

    assert f'{bobby.mention} [Bobby]' in posted_text(channel)
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == {GUILD_ID}
    warned = [record for record in records(caplog, cog) if record[0] == logging.WARNING]
    # Once, as it was done.
    assert warned == [
        (
            logging.WARNING,
            f'Rank update of server Test Server ({GUILD_ID}) after contest '
            f"{CONTEST_ID} done with the members known, as its member list hasn't "
            'fully loaded after 30 minutes.',
            False,
        )
    ]


async def test_after_a_restart_a_loading_member_list_gets_its_30_minutes(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    # Long after the rating, the bot starts while the server's members load.
    _, channel = missed
    guild.chunked = False
    restarted = RATED_AT + 40 * 60 * 60

    await cog._catch_up(restarted)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()

    guild.chunked = True
    await cog._catch_up(restarted + 10 * 60)

    channel.send.assert_awaited_once()


async def test_time_spent_unavailable_is_no_time_spent_loading(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    # Back after 40 minutes away, its member list only starts loading then.
    _, channel = missed
    guild.unavailable = True
    await cog._catch_up(NOW)
    await cog._catch_up(NOW + 40 * 60)
    guild.unavailable, guild.chunked = False, False

    await cog._catch_up(NOW + 50 * 60)
    await cog._catch_up(NOW + 79 * 60)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()

    await cog._catch_up(NOW + 80 * 60)

    channel.send.assert_awaited_once()


async def test_a_server_gone_unavailable_since_it_was_noted_still_waits(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    # Noted loading long ago, then unavailable before the next catch-up notes it.
    _, channel = missed
    guild.chunked = False
    cog._note_member_lists(NOW)
    guild.unavailable = True

    await cog._handle_contest(CONTEST, [change('Bobby', 1500, 1700)], NOW + 40 * 60)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()


async def test_a_member_list_found_loading_again_later_starts_afresh(
    cog: Any, bot: MagicMock, guild: MagicMock
) -> None:
    # Each catch-up notes the member lists, whether or not a contest is open.
    bot.guilds = [guild]
    guild.chunked = False
    await cog._catch_up(NOW)
    assert cog._loading_since == {GUILD_ID: NOW}

    await cog._catch_up(NOW + 10 * 60)  # still loading: since NOW
    assert cog._loading_since == {GUILD_ID: NOW}

    guild.chunked = True
    await cog._catch_up(NOW + 20 * 60)
    assert cog._loading_since == {}

    guild.chunked = False
    await cog._catch_up(NOW + 2 * 60 * 60)
    assert cog._loading_since == {GUILD_ID: NOW + 2 * 60 * 60}

    bot.guilds = []  # the bot left it
    await cog._catch_up(NOW + 3 * 60 * 60)
    assert cog._loading_since == {}


async def test_rating_changes_heard_while_the_member_list_loads_wait(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    _, channel = missed
    guild.chunked = False

    await type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)]))

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()


async def test_an_unavailable_server_waits_however_long_it_takes(
    cog: Any,
    guild: MagicMock,
    user_db: UserDbConn,
    missed: tuple[MagicMock, MagicMock],
) -> None:
    _, channel = missed
    guild.unavailable = True

    await cog._catch_up(RATED_AT + 47 * 60 * 60)

    channel.send.assert_not_awaited()
    assert await user_db.rank_updates.rank_update_claims(CONTEST_ID) == set()


async def test_a_contest_every_server_had_is_not_read_again(
    cog: Any, bot: MagicMock, missed: tuple[MagicMock, MagicMock]
) -> None:
    read = bot.cf_cache.rating_changes_cache.get_rating_changes_for_contest
    await cog._catch_up(NOW)
    read.reset_mock()

    await cog._catch_up(NOW + 10 * 60)

    read.assert_not_awaited()


async def test_without_a_database_the_catch_up_does_nothing_quietly(
    cog: Any,
    bot: MagicMock,
    guild: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # --nodb: TLE's caches run, but nothing can be recorded. A plain bot, as
    # a mock's setter looks into the stand-in, which refuses every look.
    saved_changes(bot, [change('Bobby', 1500, 1700)])
    cog.bot = SimpleNamespace(
        user_db=DummyUserDbConn(),
        cf_cache=bot.cf_cache,
        guilds=[guild],
        is_ready=lambda: True,
    )
    caplog.set_level(logging.INFO, logger=cog.logger.name)

    await cog._catch_up(NOW)
    await type(cog)._on_rating_changes.func(cog, event([change('Bobby', 1500, 1700)]))

    assert [
        record for record in records(caplog, cog) if record[0] >= logging.WARNING
    ] == []
