"""Tests for tle.util.discord_common, apart from bot_error_handler.

They cover the errors the access rules raise, the throttle of refusals,
``send_error_if``, giving back a use that a cooldown counted, which roles
self-service commands may hand out, and whose name the bot's status shows.
bot_error_handler has tests of its own, in
tests/kcpc/component/test_error_handler.py.
"""

import logging
from collections.abc import Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from tle import constants
from tle.access.service import AccessService
from tle.util import discord_common
from tle.util.discord_common import (
    REFUSAL_THROTTLE_SECONDS,
    AccessDenied,
    PrivateAnswerExpired,
    RefusalThrottle,
    embed_alert,
    presence_candidates,
    self_assignable_problem,
    self_removable_problem,
    send_error_if,
)

LOGGER = 'tle.util.discord_common'
# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
OTHER_GUILD_ID = 1_100_000_000_000_000_002
CHANNEL_ID = 1_200_000_000_000_000_001
ROLE_ID = 1_300_000_000_000_000_001
BOT_ROLE_ID = 1_300_000_000_000_000_009
PURGATORY_ROLE_ID = 1_300_000_000_000_000_002
MEMBER_ID = 1_400_000_000_000_000_001
# The bot's highest role is at this position.
BOT_POSITION = 10
EVERYONE = discord.Permissions(
    view_channel=True, send_messages=True, read_message_history=True
)
TLE_ROLE = 'the bot uses it to decide what members may do'


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by name, as by default, whatever the environment says."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_PURGATORY', 'Purgatory')
    # No developer role, as when TLE_DEVELOPER is unset.
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


class MonotonicClock:
    """Stands in for time.monotonic; it moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# The errors of the access rules


def test_an_access_refusal_is_a_check_failure_with_its_reply() -> None:
    error = AccessDenied('Use this command in the staff channel.')

    # So discord.py, and handlers that know only CheckFailure, treat it as one.
    assert isinstance(error, commands.CheckFailure)
    assert (error.text, error.silent, error.delete_after) == (
        'Use this command in the staff channel.',
        False,
        None,
    )
    assert str(error) == 'Use this command in the staff channel.'


def test_a_silent_refusal_needs_no_text() -> None:
    error = AccessDenied(None, silent=True)

    assert (error.text, error.silent) == (None, True)
    assert str(error) == ''


def test_a_refusal_can_say_how_long_its_reply_stays() -> None:
    assert AccessDenied('Not here.', delete_after=5).delete_after == 5


def test_a_late_private_answer_is_a_command_error_but_not_a_check_failure() -> None:
    error = PrivateAnswerExpired()

    assert isinstance(error, commands.CommandError)
    assert not isinstance(error, commands.CheckFailure)
    assert str(error) == 'The interaction expired before its private answer was sent.'
    assert str(PrivateAnswerExpired('Too late.')) == 'Too late.'


# The throttle of refusals


def test_the_throttle_lets_one_refusal_per_key_through_in_its_window() -> None:
    clock = MonotonicClock()
    throttle = RefusalThrottle(30, clock)

    assert throttle.allow((GUILD_ID, MEMBER_ID))
    clock.now += 29.5
    assert not throttle.allow((GUILD_ID, MEMBER_ID))
    clock.now += 0.5
    assert throttle.allow((GUILD_ID, MEMBER_ID))


def test_a_refusal_held_back_does_not_extend_the_window() -> None:
    clock = MonotonicClock()
    throttle = RefusalThrottle(30, clock)
    throttle.allow((GUILD_ID, MEMBER_ID))

    clock.now += 20
    assert not throttle.allow((GUILD_ID, MEMBER_ID))
    clock.now += 10  # 30 s after the one let through, 10 s after the other

    assert throttle.allow((GUILD_ID, MEMBER_ID))


def test_the_throttle_counts_keys_apart() -> None:
    throttle = RefusalThrottle(30, MonotonicClock())
    throttle.allow((GUILD_ID, MEMBER_ID))

    assert throttle.allow((OTHER_GUILD_ID, MEMBER_ID))
    assert throttle.allow((GUILD_ID, MEMBER_ID + 1))
    assert throttle.allow((None, MEMBER_ID))


def test_the_throttle_forgets_keys_whose_window_has_passed() -> None:
    clock = MonotonicClock()
    throttle = RefusalThrottle(30, clock)
    throttle.allow((GUILD_ID, 1))
    clock.now += 10
    throttle.allow((GUILD_ID, 2))
    assert len(throttle) == 2

    clock.now += 20  # the first is 30 s old
    throttle.allow((GUILD_ID, 3))
    assert len(throttle) == 2

    clock.now += 30
    throttle.allow((GUILD_ID, 4))
    assert len(throttle) == 1


def test_clearing_the_throttle_forgets_every_refusal() -> None:
    throttle = RefusalThrottle(30, MonotonicClock())
    throttle.allow((GUILD_ID, MEMBER_ID))

    throttle.clear()

    assert len(throttle) == 0
    assert throttle.allow((GUILD_ID, MEMBER_ID))


def test_the_bots_throttle_has_a_30_second_window() -> None:
    assert discord_common.refusal_throttle.window == REFUSAL_THROTTLE_SECONDS == 30


def test_a_test_may_leave_a_refusal_in_the_bots_throttle() -> None:
    # The bot's own throttle, on the real clock.
    assert discord_common.refusal_throttle.allow((GUILD_ID, MEMBER_ID))
    assert not discord_common.refusal_throttle.allow((GUILD_ID, MEMBER_ID))


def test_the_next_test_starts_with_no_refusal_throttled() -> None:
    # tests/conftest.py clears the throttle before every test, so the refusal
    # left by the test above holds nothing back here.
    assert len(discord_common.refusal_throttle) == 0
    assert discord_common.refusal_throttle.allow((GUILD_ID, MEMBER_ID))


# send_error_if


class CogError(commands.CommandError):
    pass


class SubCogError(CogError):
    pass


class Cog(commands.Cog):
    """A cog that answers its own CogError and passes on anything else."""

    def __init__(self) -> None:
        self.passed_on: list[Exception] = []

    @send_error_if(CogError, commands.BadArgument)
    async def cog_command_error(
        self, ctx: commands.Context[Any], error: Exception
    ) -> None:
        self.passed_on.append(error)


def make_context(
    *, slash: bool = False, expired: bool = False
) -> commands.Context[commands.Bot]:
    """A real context of a command in a server; with ``slash``, of a slash one.

    The interaction of a slash command has expired with ``expired``. Replies
    are recorded by an ``AsyncMock`` in place of ``send``.
    """
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    author = MagicMock(spec=discord.Member, id=MEMBER_ID)
    message = MagicMock(spec=discord.Message, guild=guild, author=author)
    interaction = None
    if slash:
        interaction = MagicMock(spec=discord.Interaction)
        interaction.is_expired.return_value = expired
    context: commands.Context[commands.Bot] = commands.Context(
        message=message,
        bot=MagicMock(spec=commands.Bot),
        view=StringView(''),
        prefix='/' if slash else ';',
        interaction=interaction,
    )
    context.send = AsyncMock()  # type: ignore[method-assign]
    return context


def send_of(ctx: commands.Context[Any]) -> AsyncMock:
    return cast(AsyncMock, ctx.send)


def alert(text: str) -> dict[str, Any]:
    return embed_alert(text).to_dict()


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
@pytest.mark.parametrize(
    'error_cls',
    [CogError, SubCogError, commands.BadArgument],
    ids=lambda error_cls: error_cls.__name__,
)
async def test_a_cog_error_is_answered_privately(
    error_cls: type[commands.CommandError], slash: bool
) -> None:
    cog, ctx = Cog(), make_context(slash=slash)
    error = error_cls("You haven't linked a handle.")

    await cog.cog_command_error(ctx, error)

    send_of(ctx).assert_awaited_once()
    assert send_of(ctx).await_args is not None
    options = dict(send_of(ctx).await_args.kwargs)
    assert options.pop('embed').to_dict() == alert("You haven't linked a handle.")
    assert options == {'ephemeral': True}
    assert getattr(error, 'handled', False)  # so bot_error_handler stays quiet
    assert cog.passed_on == []


async def test_any_other_error_is_passed_on() -> None:
    cog, ctx = Cog(), make_context()
    error = commands.CommandError('Something else.')

    await cog.cog_command_error(ctx, error)

    send_of(ctx).assert_not_awaited()
    assert cog.passed_on == [error]
    assert not getattr(error, 'handled', False)


async def test_a_cog_error_is_not_answered_once_the_interaction_has_expired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # discord.py would post the answer in the channel, for everyone to see.
    cog, ctx = Cog(), make_context(slash=True, expired=True)
    error = CogError("You haven't linked a handle.")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await cog.cog_command_error(ctx, error)

    send_of(ctx).assert_not_awaited()
    assert getattr(error, 'handled', False)
    assert [record.levelno for record in caplog.records] == [logging.INFO]


@pytest.mark.parametrize(
    ('failure', 'level'),
    [
        (
            discord.NotFound(
                MagicMock(status=404, reason='Not Found'), 'Unknown interaction'
            ),
            logging.WARNING,
        ),
        (PrivateAnswerExpired(), logging.INFO),
    ],
    ids=['discord refuses it', 'the context refuses it'],
)
async def test_an_answer_that_fails_is_only_logged(
    failure: Exception, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    cog, ctx = Cog(), make_context(slash=True)
    send_of(ctx).side_effect = failure
    error = CogError("You haven't linked a handle.")

    with caplog.at_level(logging.INFO, logger=LOGGER):
        await cog.cog_command_error(ctx, error)  # raises nothing

    assert getattr(error, 'handled', False)
    assert [record.levelno for record in caplog.records] == [level]


# Giving back a use that a cooldown counted


async def test_undo_cooldown_gives_back_the_use_the_cooldown_counted() -> None:
    @commands.command()
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def heavy(ctx: commands.Context[Any]) -> None:
        pass

    ctx = make_context()
    ctx.message.created_at = discord.utils.utcnow()
    ctx.message.edited_at = None
    ctx.bot._before_invoke = None  # the bot has no hooks
    await heavy.prepare(ctx)
    assert heavy.is_on_cooldown(ctx)

    discord_common.undo_cooldown(ctx)

    assert not heavy.is_on_cooldown(ctx)
    await heavy.prepare(ctx)  # not CommandOnCooldown
    with pytest.raises(commands.CommandOnCooldown):
        await heavy.prepare(ctx)


# Once at a time in a server


def server_context(guild_id: int, member_id: int) -> commands.Context[commands.Bot]:
    guild = MagicMock(spec=discord.Guild, id=guild_id)
    author = MagicMock(spec=discord.Member, id=member_id)
    message = MagicMock(spec=discord.Message, guild=guild, author=author)
    return commands.Context(
        message=message,
        bot=MagicMock(spec=commands.Bot),
        view=StringView(''),
        prefix=';',
    )


async def test_once_at_a_time_in_server_refuses_a_second_use_in_the_server() -> None:
    @commands.command()
    @discord_common.once_at_a_time_in_server()
    async def heavy(ctx: commands.Context[Any]) -> None:
        pass

    limit = heavy._max_concurrency
    assert limit is not None
    running = server_context(GUILD_ID, MEMBER_ID)
    await limit.acquire(running)

    with pytest.raises(commands.MaxConcurrencyReached) as refused:
        await limit.acquire(server_context(GUILD_ID, MEMBER_ID + 1))
    await limit.acquire(server_context(GUILD_ID + 1, MEMBER_ID))  # another server

    assert (refused.value.number, refused.value.per) == (1, commands.BucketType.guild)
    # Once it ends, the next can run.
    await limit.release(running.message)
    await limit.acquire(server_context(GUILD_ID, MEMBER_ID + 1))


async def test_a_refused_use_giving_its_place_back_lets_nothing_through() -> None:
    # A hybrid command's slash form gives its place back once it ends, even
    # when it was refused (discord.py 2.7): with discord.py's own limit, each
    # refusal let the next use run alongside the one running.
    limit = discord_common._OnceInServer(1, per=commands.BucketType.guild, wait=False)
    running = server_context(GUILD_ID, MEMBER_ID)
    await limit.acquire(running)

    for member_id in (MEMBER_ID + 1, MEMBER_ID + 2):
        refused = server_context(GUILD_ID, member_id)
        with pytest.raises(commands.MaxConcurrencyReached):
            await limit.acquire(refused)
        await limit.release(refused.message)


async def test_a_place_given_back_twice_is_given_back_once() -> None:
    # A use that fails once it has its place, such as on its cooldown, gives
    # it back by its context, then, on slash, again by its message.
    limit = discord_common._OnceInServer(1, per=commands.BucketType.guild, wait=False)
    failed = server_context(GUILD_ID, MEMBER_ID)
    await limit.acquire(failed)
    await limit.release(failed)
    # Meanwhile another use starts.
    running = server_context(GUILD_ID, MEMBER_ID + 1)
    await limit.acquire(running)
    await limit.release(failed.message)

    with pytest.raises(commands.MaxConcurrencyReached):
        await limit.acquire(server_context(GUILD_ID, MEMBER_ID + 2))


def test_once_at_a_time_in_server_survives_copying_the_command() -> None:
    # Put under the command's decorator, as on ;vc and the plots, the limit is
    # the function's, and every copy of the command shares it, as a cooldown.
    # Put above, discord.py copies the limit with the command: the copy must
    # still give back only a place it gave.
    limit = discord_common._OnceInServer(1, per=commands.BucketType.guild, wait=False)

    copied = limit.copy()

    assert type(copied) is discord_common._OnceInServer
    assert (copied.number, copied.per, copied.wait) == (
        1,
        commands.BucketType.guild,
        False,
    )


@pytest.mark.parametrize(('low', 'high'), [(1, 1000), (0, 5)])
def test_a_number_out_of_range_gets_the_range_it_must_be_in(
    low: int, high: int
) -> None:
    error = commands.RangeError(high + 1, minimum=low, maximum=high)

    assert discord_common.input_error_text(error) == (
        f'Give a number from {low} to {high}.'
    )


@pytest.mark.parametrize(
    'error',
    [
        commands.RangeError('x' * 70, minimum=1, maximum=60),
        commands.RangeError(0, minimum=None, maximum=60),
    ],
    ids=['too much text', 'no lower bound'],
)
def test_other_ranges_keep_discord_py_s_text(error: commands.RangeError) -> None:
    assert discord_common.input_error_text(error) == str(error)


def test_undo_cooldown_outside_a_command_does_nothing() -> None:
    ctx = make_context()
    assert ctx.command is None

    discord_common.undo_cooldown(ctx)  # raises nothing


# Self-service roles


def make_role(
    guild: MagicMock,
    role_id: int,
    name: str,
    *,
    position: int = 1,
    permissions: discord.Permissions | None = None,
    managed: bool = False,
) -> discord.Role:
    return discord.Role(
        guild=guild,
        state=MagicMock(),
        data={
            'id': role_id,
            'name': name,
            'position': position,
            'permissions': str((permissions or discord.Permissions.none()).value),
            'managed': managed,
        },
    )


def make_channel(
    guild: MagicMock, overwrites: dict[int, discord.PermissionOverwrite]
) -> discord.TextChannel:
    """A text channel in ``guild`` with ``overwrites`` for these role ids."""
    payload = []
    for role_id, overwrite in overwrites.items():
        allow, deny = overwrite.pair()
        payload.append(
            {
                'id': str(role_id),
                'type': 0,  # a role's
                'allow': str(allow.value),
                'deny': str(deny.value),
            }
        )
    return discord.TextChannel(
        state=MagicMock(),
        guild=guild,
        data={
            'id': CHANNEL_ID,
            'type': 0,
            'name': 'staff',
            'position': 0,
            'permission_overwrites': payload,
        },
    )


@pytest.fixture
def guild() -> MagicMock:
    """A server where @everyone may read and talk, with no channels yet."""
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.default_role = make_role(
        guild, GUILD_ID, '@everyone', position=0, permissions=EVERYONE
    )
    guild.channels = []
    return guild


def bot_member(guild: MagicMock, top_role: discord.Role | None = None) -> MagicMock:
    """The bot in ``guild``, whose highest role is ``top_role`` or its own."""
    me = MagicMock(spec=discord.Member)
    me.top_role = top_role or make_role(
        guild, BOT_ROLE_ID, 'TLE', position=BOT_POSITION, managed=True
    )
    return me


@pytest.fixture
def role(guild: MagicMock) -> discord.Role:
    """A role a member may take: below the bot, granting nothing more."""
    return make_role(guild, ROLE_ID, 'Contest pings', position=3, permissions=EVERYONE)


def test_an_ordinary_role_may_be_handed_out(
    guild: MagicMock, role: discord.Role
) -> None:
    # Channels may set permissions for other roles, and for @everyone.
    guild.channels = [
        make_channel(
            guild, {GUILD_ID: discord.PermissionOverwrite(view_channel=False)}
        ),
        make_channel(
            guild, {BOT_ROLE_ID: discord.PermissionOverwrite(view_channel=True)}
        ),
    ]

    assert self_assignable_problem(role, bot_member(guild)) is None


def test_everyone_is_refused(guild: MagicMock) -> None:
    problem = self_assignable_problem(guild.default_role, bot_member(guild))

    assert problem == 'everyone has it already'


def test_a_managed_role_is_refused(guild: MagicMock) -> None:
    booster = make_role(guild, ROLE_ID, 'Server Booster', position=2, managed=True)

    problem = self_assignable_problem(booster, bot_member(guild))

    assert problem == 'it is managed by Discord or an integration'


@pytest.mark.parametrize('higher', [False, True], ids=['the same role', 'higher'])
def test_a_role_at_or_above_the_bots_highest_role_is_refused(
    guild: MagicMock, higher: bool
) -> None:
    # Admins gave the bot an ordinary role as its highest.
    bots = make_role(guild, BOT_ROLE_ID, 'Bots', position=BOT_POSITION)
    role = make_role(guild, ROLE_ID, 'Veterans', position=BOT_POSITION + 1)

    problem = self_assignable_problem(role if higher else bots, bot_member(guild, bots))

    assert problem == 'it is not below my highest role'


@pytest.mark.parametrize('by_id', [False, True], ids=['by name', 'by id'])
@pytest.mark.parametrize(
    'setting', ['TLE_ADMIN', 'TLE_MODERATOR', 'TLE_TRUSTED', 'TLE_PURGATORY']
)
def test_tles_own_roles_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    guild: MagicMock,
    role: discord.Role,
    setting: str,
    by_id: bool,
) -> None:
    monkeypatch.setattr(constants, setting, ROLE_ID if by_id else role.name)

    assert self_assignable_problem(role, bot_member(guild)) == TLE_ROLE


def test_the_developer_role_is_refused(
    monkeypatch: pytest.MonkeyPatch, guild: MagicMock, role: discord.Role
) -> None:
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', ROLE_ID)

    assert self_assignable_problem(role, bot_member(guild)) == TLE_ROLE


def test_without_a_developer_role_no_more_roles_are_refused(
    monkeypatch: pytest.MonkeyPatch, guild: MagicMock, role: discord.Role
) -> None:
    # None, as tle.constants gives when TLE_DEVELOPER is unset.
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)

    assert self_assignable_problem(role, bot_member(guild)) is None


def test_tle_role_settings_match_ids_to_ids_and_names_to_names(
    monkeypatch: pytest.MonkeyPatch, guild: MagicMock, role: discord.Role
) -> None:
    # A name that looks like the role's id is still a name.
    monkeypatch.setattr(constants, 'TLE_ADMIN', str(ROLE_ID))
    monkeypatch.setattr(constants, 'TLE_MODERATOR', ROLE_ID + 1)

    assert self_assignable_problem(role, bot_member(guild)) is None


@pytest.mark.parametrize(
    'permissions',
    [
        discord.Permissions(manage_messages=True),
        discord.Permissions(view_channel=True, mention_everyone=True),
        discord.Permissions(administrator=True),
    ],
    ids=['manage messages', 'mention everyone', 'administrator'],
)
def test_a_role_granting_more_than_everyone_has_is_refused(
    guild: MagicMock, permissions: discord.Permissions
) -> None:
    role = make_role(guild, ROLE_ID, 'Helpers', position=3, permissions=permissions)

    problem = self_assignable_problem(role, bot_member(guild))

    assert problem == 'it grants permissions beyond what everyone has'


def test_a_role_granting_less_than_everyone_has_may_be_handed_out(
    guild: MagicMock,
) -> None:
    role = make_role(
        guild,
        ROLE_ID,
        'Readers',
        position=3,
        permissions=discord.Permissions(view_channel=True),
    )

    assert self_assignable_problem(role, bot_member(guild)) is None


@pytest.mark.parametrize(
    'overwrite',
    [
        discord.PermissionOverwrite(view_channel=True),
        discord.PermissionOverwrite(send_messages=False),
    ],
    ids=['allows', 'denies'],
)
def test_a_role_that_a_channel_sets_permissions_for_is_refused(
    guild: MagicMock, role: discord.Role, overwrite: discord.PermissionOverwrite
) -> None:
    guild.channels = [
        make_channel(guild, {}),
        make_channel(guild, {ROLE_ID: overwrite}),
    ]

    problem = self_assignable_problem(role, bot_member(guild))

    assert problem == 'some channels set permissions for it'


def test_a_channel_overwrite_that_changes_nothing_does_not_count(
    guild: MagicMock, role: discord.Role
) -> None:
    guild.channels = [make_channel(guild, {ROLE_ID: discord.PermissionOverwrite()})]

    assert self_assignable_problem(role, bot_member(guild)) is None


def test_the_first_problem_found_is_the_one_given(
    monkeypatch: pytest.MonkeyPatch, guild: MagicMock
) -> None:
    # A moderator role with permissions of its own, everywhere.
    role = make_role(
        guild,
        ROLE_ID,
        'Moderator',
        position=3,
        permissions=discord.Permissions(manage_messages=True),
    )
    guild.channels = [
        make_channel(guild, {ROLE_ID: discord.PermissionOverwrite(view_channel=True)})
    ]

    assert self_assignable_problem(role, bot_member(guild)) == TLE_ROLE


# Self-service roles taken away


def test_a_role_that_only_adds_may_be_taken_away(guild: MagicMock) -> None:
    # Losing permissions beyond @everyone's, or what channels allow it, only
    # lowers a member's rights.
    role = make_role(
        guild,
        ROLE_ID,
        'Helpers',
        position=3,
        permissions=discord.Permissions(manage_messages=True),
    )
    guild.channels = [
        make_channel(guild, {ROLE_ID: discord.PermissionOverwrite(view_channel=True)})
    ]

    assert self_removable_problem(role, bot_member(guild)) is None
    assert self_assignable_problem(role, bot_member(guild)) is not None


def test_a_role_that_a_channel_denies_permissions_is_not_taken_away(
    guild: MagicMock, role: discord.Role
) -> None:
    # Losing it would let the member do what the channel denies the role.
    overwrite = discord.PermissionOverwrite(view_channel=True, send_messages=False)
    guild.channels = [make_channel(guild, {ROLE_ID: overwrite})]

    problem = self_removable_problem(role, bot_member(guild))

    assert problem == 'some channels deny it permissions'


@pytest.mark.parametrize(
    'setting', ['TLE_ADMIN', 'TLE_MODERATOR', 'TLE_TRUSTED', 'TLE_PURGATORY']
)
def test_tles_own_roles_are_not_taken_away(
    monkeypatch: pytest.MonkeyPatch,
    guild: MagicMock,
    role: discord.Role,
    setting: str,
) -> None:
    # Above all purgatory, whose loss would raise the member's rights.
    monkeypatch.setattr(constants, setting, role.name)

    assert self_removable_problem(role, bot_member(guild)) == TLE_ROLE


def test_roles_the_bot_cannot_manage_are_not_taken_away(guild: MagicMock) -> None:
    booster = make_role(guild, ROLE_ID, 'Server Booster', position=2, managed=True)
    seniors = make_role(guild, ROLE_ID + 1, 'Seniors', position=BOT_POSITION + 1)
    me = bot_member(guild)

    assert self_removable_problem(guild.default_role, me) == 'everyone has it already'
    assert self_removable_problem(booster, me) == (
        'it is managed by Discord or an integration'
    )
    assert self_removable_problem(seniors, me) == 'it is not below my highest role'


# Whether a member has one of TLE's roles


@pytest.mark.parametrize('by_id', [False, True], ids=['by name', 'by id'])
def test_a_role_is_found_by_its_id_or_its_name(
    guild: MagicMock, role: discord.Role, by_id: bool
) -> None:
    member = make_member('Alice', GUILD_ID, guild.default_role, role)

    assert discord_common.has_role(member, ROLE_ID if by_id else 'Contest pings')
    assert not discord_common.has_role(member, BOT_ROLE_ID if by_id else 'TLE')


@pytest.mark.parametrize('setting', [GUILD_ID, '@everyone'], ids=['its id', 'its name'])
def test_the_default_role_never_counts(guild: MagicMock, setting: str | int) -> None:
    # Every member has @everyone, whose id is the server's: a setting that
    # names it would give its role to every member.
    member = make_member('Alice', GUILD_ID, guild.default_role)

    assert not discord_common.has_role(member, setting)


# Presence


class FakeAccess:
    """Stands in for the access service: only these servers are allowed."""

    def __init__(self, *allowed: int) -> None:
        self.allowed = set(allowed)
        self.asked: list[int | None] = []

    def guild_allowed(self, guild_id: int | None) -> bool:
        self.asked.append(guild_id)
        return guild_id in self.allowed


class FakeBot:
    """A bot with these members and, if given, an access service."""

    def __init__(self, *members: MagicMock, access: FakeAccess | None = None) -> None:
        self.members = list(members)
        if access is not None:
            self.access = access
        self.change_presence = AsyncMock()

    def get_all_members(self) -> Iterator[MagicMock]:
        return iter(self.members)


def make_member(name: str, guild_id: int, *roles: discord.Role) -> MagicMock:
    member = MagicMock(spec=discord.Member, display_name=name)
    member.guild = MagicMock(spec=discord.Guild, id=guild_id)
    member.roles = list(roles)
    return member


@pytest.fixture
def purgatory(guild: MagicMock) -> discord.Role:
    return make_role(guild, PURGATORY_ROLE_ID, 'Purgatory', position=2)


def test_without_an_access_service_members_of_every_server_count() -> None:
    alice = make_member('Alice', GUILD_ID)
    bob = make_member('Bob', OTHER_GUILD_ID)

    assert presence_candidates(FakeBot(alice, bob)) == [alice, bob]


def test_only_members_of_allowed_servers_count() -> None:
    alice = make_member('Alice', GUILD_ID)
    mallory = make_member('Mallory', OTHER_GUILD_ID)
    access = FakeAccess(GUILD_ID)

    assert presence_candidates(FakeBot(mallory, alice, access=access)) == [alice]
    assert access.asked == [OTHER_GUILD_ID, GUILD_ID]


@pytest.mark.parametrize('by_id', [False, True], ids=['by name', 'by id'])
def test_members_in_purgatory_never_count(
    monkeypatch: pytest.MonkeyPatch, purgatory: discord.Role, by_id: bool
) -> None:
    monkeypatch.setattr(
        constants, 'TLE_PURGATORY', PURGATORY_ROLE_ID if by_id else 'Purgatory'
    )
    alice = make_member('Alice', GUILD_ID)
    eve = make_member('Eve', GUILD_ID, purgatory)

    assert presence_candidates(FakeBot(eve, alice)) == [alice]
    assert presence_candidates(FakeBot(eve, alice, access=FakeAccess(GUILD_ID))) == [
        alice
    ]


class FakeTask:
    """What presence() makes with tasks.task, recorded instead of run."""

    def __init__(self, name: str, func: Callable[[Any], Awaitable[None]]) -> None:
        self.name = name
        self.func = func
        self.started = False

    def start(self) -> None:
        self.started = True


@pytest.fixture
def made_tasks(monkeypatch: pytest.MonkeyPatch) -> list[FakeTask]:
    """The tasks presence() makes; none runs on its own, and it never waits."""
    # Imported before tasks, which can't be imported first (see presence).
    import tle.util.codeforces_common  # noqa: F401
    from tle.util import tasks

    made: list[FakeTask] = []

    def task(
        *, name: str, waiter: Any = None, exception_handler: Any = None
    ) -> Callable[[Callable[[Any], Awaitable[None]]], FakeTask]:
        def decorator(func: Callable[[Any], Awaitable[None]]) -> FakeTask:
            made.append(FakeTask(name, func))
            return made[-1]

        return decorator

    monkeypatch.setattr(tasks, 'task', task)
    monkeypatch.setattr(discord_common, 'asyncio', SimpleNamespace(sleep=AsyncMock()))
    return made


async def test_presence_shows_a_member_of_an_allowed_server(
    made_tasks: list[FakeTask],
) -> None:
    alice = make_member('Alice', GUILD_ID)
    bot = FakeBot(
        make_member('Mallory', OTHER_GUILD_ID), alice, access=FakeAccess(GUILD_ID)
    )

    await discord_common.presence(bot)

    activity = bot.change_presence.await_args.kwargs['activity']
    assert (activity.type, activity.name) == (
        discord.ActivityType.listening,
        'your commands',
    )
    cast(AsyncMock, discord_common.asyncio.sleep).assert_awaited_once_with(60)
    (task,) = made_tasks
    assert (task.name, task.started) == ('OrzUpdate', True)

    await task.func(None)

    assert bot.change_presence.await_count == 2
    assert bot.change_presence.await_args.kwargs == {
        'activity': discord.Game(name='Alice orz')
    }


async def test_presence_changes_nothing_when_no_member_can_be_shown(
    made_tasks: list[FakeTask],
) -> None:
    bot = FakeBot(make_member('Mallory', OTHER_GUILD_ID), access=FakeAccess(GUILD_ID))
    await discord_common.presence(bot)
    (task,) = made_tasks

    await task.func(None)  # raises nothing

    bot.change_presence.assert_awaited_once()  # only the first, 'your commands'


async def test_a_button_is_allowed_by_the_access_rules_of_its_command() -> None:
    access = SimpleNamespace(component_allowed=AsyncMock(return_value=False))
    interaction = cast(
        discord.Interaction, SimpleNamespace(client=SimpleNamespace(access=access))
    )

    assert await discord_common.button_allowed(interaction, 'duel accept') is False
    access.component_allowed.assert_awaited_once_with(interaction, 'duel accept')

    access.component_allowed.return_value = True
    assert await discord_common.button_allowed(interaction, 'ratedvc') is True


async def test_a_bot_without_an_access_service_allows_every_button() -> None:
    interaction = cast(discord.Interaction, SimpleNamespace(client=SimpleNamespace()))

    assert await discord_common.button_allowed(interaction, 'duel accept') is True


# Discord's limits


def long_embed(characters: int) -> discord.Embed:
    return discord.Embed(description='x' * characters)


def test_embed_batches_hold_at_most_10_embeds() -> None:
    embeds = [long_embed(10) for _ in range(25)]

    batches = discord_common.embed_batches(embeds)

    assert [len(batch) for batch in batches] == [10, 10, 5]
    assert [embed for batch in batches for embed in batch] == embeds


def test_embed_batches_hold_at_most_6000_characters() -> None:
    embeds = [long_embed(1000) for _ in range(7)] + [long_embed(5000), long_embed(1)]

    batches = discord_common.embed_batches(embeds)

    # 6000 characters fit exactly; the next embed starts a new message.
    assert [len(batch) for batch in batches] == [6, 2, 1]
    assert [sum(len(embed) for embed in batch) for batch in batches] == [
        6000,
        6000,
        1,
    ]
    assert [embed for batch in batches for embed in batch] == embeds


def test_embed_batches_can_keep_room_free() -> None:
    embeds = [long_embed(1000) for _ in range(6)]

    batches = discord_common.embed_batches(embeds, characters=5900)

    assert [len(batch) for batch in batches] == [5, 1]


def test_no_embeds_make_no_batches() -> None:
    assert discord_common.embed_batches([]) == []


def test_chunks_join_lines_up_to_the_limit_and_cut_a_line_too_long() -> None:
    assert discord_common.chunks(['ab', 'cd', 'ef'], 5) == ['ab\ncd', 'ef']
    assert discord_common.chunks(['a', 'b', 'c'], 100, most=2) == ['a\nb', 'c']
    assert discord_common.chunks(['abcdef'], 4) == ['abc…']
    assert discord_common.chunks([], 10) == []


def test_embed_pages_split_fields_within_discord_s_limits() -> None:
    lines = [f'line {number:03} ' + 'x' * 90 for number in range(300)]

    pages = discord_common.embed_pages(
        discord.Embed(title='Results'),
        [('Rating changes', lines)],
        lambda: discord.Embed(title='Results, continued'),
        footer_room=100,
    )

    assert len(pages) > 1
    assert [page.title for page in pages[1:]] == ['Results, continued'] * (
        len(pages) - 1
    )
    for page in pages:
        assert len(page.fields) <= discord_common.FIELDS_PER_EMBED
        assert len(page) <= discord_common.EMBED_LIMIT - 100
        assert all(
            len(str(field.value)) <= discord_common.FIELD_LIMIT for field in page.fields
        )
    names = [field.name for page in pages for field in page.fields]
    assert names[0] == 'Rating changes'
    assert set(names[1:]) == {'Rating changes, continued'}
    shown = [
        line
        for page in pages
        for field in page.fields
        for line in str(field.value).split('\n')
    ]
    assert shown == lines


# Roles the bot gives

MODERATION_FLAGS = [name for name, value in discord_common.MODERATION if value]


def given_member(guild: MagicMock, me: MagicMock) -> MagicMock:
    """A member of ``guild``, where the bot is ``me``; roles given are recorded."""
    guild.me = me
    member = MagicMock(spec=discord.Member, guild=guild)
    member.add_roles = AsyncMock()
    return member


def test_the_moderation_permissions_are_these() -> None:
    assert sorted(MODERATION_FLAGS) == sorted(
        [
            'administrator',
            'manage_guild',
            'manage_roles',
            'manage_channels',
            'manage_messages',
            'manage_webhooks',
            'manage_nicknames',
            'manage_events',
            'manage_threads',
            'kick_members',
            'ban_members',
            'moderate_members',
            'mention_everyone',
            'view_audit_log',
            'mute_members',
            'deafen_members',
            'move_members',
            'manage_expressions',
        ]
    )


@pytest.mark.parametrize('flag', MODERATION_FLAGS)
def test_a_role_granting_a_moderation_permission_is_not_given(
    guild: MagicMock, flag: str
) -> None:
    role = make_role(
        guild,
        ROLE_ID,
        'Expert',
        position=3,
        permissions=discord.Permissions(**{flag: True}),
    )

    problem = discord_common.grantable_problem(role, bot_member(guild))

    assert problem == discord_common.RoleProblem(
        'permissions', f'it grants {discord_common.permission_names([flag])}'
    )


def test_a_role_with_harmless_permissions_and_overwrites_may_be_given(
    guild: MagicMock,
) -> None:
    # Rank roles may open channels, and grant what members may have.
    role = make_role(
        guild,
        ROLE_ID,
        'Expert',
        position=3,
        permissions=discord.Permissions(embed_links=True, attach_files=True),
    )
    guild.channels = [
        make_channel(guild, {ROLE_ID: discord.PermissionOverwrite(view_channel=True)})
    ]

    assert discord_common.grantable_problem(role, bot_member(guild)) is None


@pytest.mark.parametrize(
    ('kwargs', 'kind', 'text'),
    [
        (
            {'role_id': GUILD_ID, 'name': '@everyone'},
            'everyone',
            'everyone has it already',
        ),
        ({'managed': True}, 'managed', 'it is managed by Discord or an integration'),
        ({'position': BOT_POSITION}, 'above', 'it is not below my highest role'),
        ({'position': BOT_POSITION + 1}, 'above', 'it is not below my highest role'),
        ({'name': 'Admin'}, 'staff', 'the bot uses it to decide what members may do'),
        (
            {'name': 'Moderator'},
            'staff',
            'the bot uses it to decide what members may do',
        ),
        (
            {'name': 'Purgatory'},
            'staff',
            'the bot uses it to decide what members may do',
        ),
    ],
    ids=[
        'everyone',
        'managed',
        'level with the bot',
        'above',
        'admin',
        'moderator',
        'purgatory',
    ],
)
def test_a_role_the_bot_must_not_give_says_why(
    guild: MagicMock, kwargs: dict[str, Any], kind: str, text: str
) -> None:
    kwargs.setdefault('role_id', ROLE_ID)
    kwargs.setdefault('name', 'Expert')
    kwargs.setdefault('position', 3)
    role = make_role(guild, kwargs.pop('role_id'), kwargs.pop('name'), **kwargs)

    assert discord_common.grantable_problem(role, bot_member(guild)) == (
        discord_common.RoleProblem(kind, text)  # type: ignore[arg-type]
    )


def test_the_developer_role_is_not_given(
    guild: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', ROLE_ID)
    role = make_role(guild, ROLE_ID, 'Developers', position=3)

    problem = discord_common.grantable_problem(role, bot_member(guild))

    assert problem is not None and problem.kind == 'staff'


def test_the_trusted_role_may_be_given(guild: MagicMock) -> None:
    role = make_role(guild, ROLE_ID, 'Trusted', position=3)

    assert discord_common.grantable_problem(role, bot_member(guild)) is None


async def test_give_role_gives_a_role_that_passes_the_check(guild: MagicMock) -> None:
    role = make_role(guild, ROLE_ID, 'Expert', position=3)
    me = bot_member(guild)
    me.guild_permissions = discord.Permissions(manage_roles=True)
    member = given_member(guild, me)

    await discord_common.give_role(member, role, reason='Rank update')

    member.add_roles.assert_awaited_once_with(role, reason='Rank update')


async def test_give_role_refuses_before_asking_discord(guild: MagicMock) -> None:
    role = make_role(
        guild,
        ROLE_ID,
        'Expert',
        position=3,
        permissions=discord.Permissions(kick_members=True),
    )
    me = bot_member(guild)
    me.guild_permissions = discord.Permissions(manage_roles=True)
    member = given_member(guild, me)

    with pytest.raises(discord_common.RoleRefused) as refused:
        await discord_common.give_role(member, role, reason='Rank update')

    assert refused.value.role is role
    assert refused.value.problem.text == 'it grants Kick Members'
    member.add_roles.assert_not_awaited()


async def test_a_role_members_give_themselves_is_checked_more_strictly(
    guild: MagicMock,
) -> None:
    role = make_role(
        guild,
        ROLE_ID,
        'Duelist',
        position=3,
        permissions=discord.Permissions(embed_links=True),
    )
    me = bot_member(guild)
    me.guild_permissions = discord.Permissions(manage_roles=True)
    member = given_member(guild, me)

    # A rank role may grant it; a role any member may take, not.
    await discord_common.give_role(member, role, reason='Rank update')
    with pytest.raises(discord_common.RoleRefused) as refused:
        await discord_common.give_role(
            member, role, reason='Member asked', self_service=True
        )

    assert refused.value.problem.text == (
        'it grants permissions beyond what everyone has'
    )
    member.add_roles.assert_awaited_once()


async def test_give_role_without_manage_roles_is_refused(guild: MagicMock) -> None:
    role = make_role(guild, ROLE_ID, 'Expert', position=3)
    me = bot_member(guild)
    me.guild_permissions = discord.Permissions.none()
    member = given_member(guild, me)

    with pytest.raises(discord_common.RoleRefused) as refused:
        await discord_common.give_role(member, role, reason='Rank update')

    assert refused.value.problem == discord_common.RoleProblem(
        'discord', 'I need the Manage Roles permission'
    )
    member.add_roles.assert_not_awaited()


async def test_discord_refusing_a_role_is_a_role_refused(guild: MagicMock) -> None:
    role = make_role(guild, ROLE_ID, 'Expert', position=3)
    me = bot_member(guild)
    me.guild_permissions = discord.Permissions(manage_roles=True)
    member = given_member(guild, me)
    forbidden = discord.Forbidden(
        MagicMock(status=403, reason='Forbidden'), 'Missing Permissions'
    )
    member.add_roles.side_effect = forbidden

    with pytest.raises(discord_common.RoleRefused) as refused:
        await discord_common.give_role(member, role, reason='Rank update')

    assert refused.value.problem.kind == 'discord'
    assert refused.value.__cause__ is forbidden


def test_only_role_finds_a_role_by_id_or_by_a_name_one_role_has(
    guild: MagicMock,
) -> None:
    trusted = make_role(guild, ROLE_ID, 'Trusted', position=3)
    shared = [
        make_role(guild, ROLE_ID + 1, 'Shared'),
        make_role(guild, ROLE_ID + 2, 'Shared'),
    ]
    guild.roles = [guild.default_role, trusted, *shared]
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )

    assert discord_common.only_role(guild, 'Trusted') is trusted
    assert discord_common.only_role(guild, ROLE_ID) is trusted
    # Which of two is meant can't be told; and @everyone is never given.
    assert discord_common.only_role(guild, 'Shared') is None
    assert discord_common.shares_its_name(guild, 'Shared')
    assert not discord_common.shares_its_name(guild, 'Trusted')
    assert not discord_common.shares_its_name(guild, ROLE_ID + 1)
    assert discord_common.only_role(guild, '@everyone') is None
    assert discord_common.only_role(guild, GUILD_ID) is None
    assert discord_common.only_role(guild, 'Missing') is None


def test_a_rank_or_ping_role_may_not_be_the_trusted_role(guild: MagicMock) -> None:
    # The bot gives it through its own commands, never for a rank or pings.
    role = make_role(guild, ROLE_ID, 'Trusted', position=3)

    problem = discord_common.chosen_role_problem(role, bot_member(guild))

    assert problem == discord_common.RoleProblem(
        'staff', 'the bot uses it to decide what members may do'
    )


def test_the_bot_s_own_highest_role_is_not_given(guild: MagicMock) -> None:
    top = make_role(guild, BOT_ROLE_ID, 'TLE', position=BOT_POSITION)

    problem = discord_common.grantable_problem(top, bot_member(guild, top))

    assert problem == discord_common.RoleProblem(
        'above', 'it is not below my highest role'
    )


# The staff roles: chosen in a server, or else named in .env

ADMIN_ROLE_ID = ROLE_ID + 10
CHOSEN_ROLE_ID = ROLE_ID + 20


def staff_server(guild: MagicMock, *roles: discord.Role) -> None:
    """Gives ``guild`` ``roles`` besides @everyone, found by ID as Discord does."""
    guild.roles = [guild.default_role, *roles]
    guild.get_role.side_effect = lambda role_id: next(
        (role for role in guild.roles if role.id == role_id), None
    )


def staff_member(guild: MagicMock, *roles: discord.Role) -> MagicMock:
    member = MagicMock(spec=discord.Member, id=MEMBER_ID, guild=guild)
    member.roles = [guild.default_role, *roles]
    return member


def choose(chosen: dict[int, dict[str, int | None]]) -> None:
    """Has each server choose its staff roles as ``chosen`` says, by server ID."""
    discord_common.use_chosen_staff_roles(lambda guild_id: chosen.get(guild_id, {}))


def test_the_staff_levels_are_those_a_server_can_store() -> None:
    from tle.access.settings import STAFF_ROLE_LEVELS

    assert discord_common.STAFF_LEVELS == STAFF_ROLE_LEVELS
    assert set(discord_common.STAFF_SETTINGS) == set(STAFF_ROLE_LEVELS)


def test_without_a_choice_the_setting_in_env_gives_the_level(guild: MagicMock) -> None:
    admin = make_role(guild, ADMIN_ROLE_ID, 'Admin')
    staff_server(guild, admin)

    assert discord_common.staff_role_setting(GUILD_ID, 'admin') == 'Admin'
    assert discord_common.staff_role(guild, 'admin') is admin
    assert discord_common.has_staff_role(staff_member(guild, admin), 'admin')
    assert not discord_common.has_staff_role(staff_member(guild), 'admin')


def test_a_chosen_role_gives_the_level_in_place_of_env(guild: MagicMock) -> None:
    admin = make_role(guild, ADMIN_ROLE_ID, 'Admin')
    chosen = make_role(guild, CHOSEN_ROLE_ID, 'Committee')
    staff_server(guild, admin, chosen)
    choose({GUILD_ID: {'admin': CHOSEN_ROLE_ID}})

    assert discord_common.staff_role_setting(GUILD_ID, 'admin') == CHOSEN_ROLE_ID
    assert discord_common.staff_role(guild, 'admin') is chosen
    assert discord_common.has_staff_role(staff_member(guild, chosen), 'admin')
    # The role .env names no longer counts here,
    assert not discord_common.has_staff_role(staff_member(guild, admin), 'admin')
    # nor does a role chosen for another level, or another server's choice.
    assert not discord_common.has_staff_role(staff_member(guild, chosen), 'moderator')
    assert discord_common.staff_role_setting(OTHER_GUILD_ID, 'admin') == 'Admin'


def test_a_chosen_role_counts_however_it_is_renamed(guild: MagicMock) -> None:
    renamed = make_role(guild, CHOSEN_ROLE_ID, 'Admin')
    copy = make_role(guild, CHOSEN_ROLE_ID + 1, 'Admin')
    staff_server(guild, renamed, copy)
    choose({GUILD_ID: {'admin': CHOSEN_ROLE_ID}})

    # A role chosen by ID still counts when another has its name; the other
    # never does.
    assert discord_common.has_staff_role(staff_member(guild, renamed), 'admin')
    assert not discord_common.has_staff_role(staff_member(guild, copy), 'admin')


def test_a_choice_that_could_not_be_read_gives_the_level_to_no_role(
    guild: MagicMock,
) -> None:
    admin = make_role(guild, ADMIN_ROLE_ID, 'Admin')
    staff_server(guild, admin)
    choose({GUILD_ID: {'admin': None}})

    assert discord_common.staff_role_setting(GUILD_ID, 'admin') is None
    assert discord_common.staff_role(guild, 'admin') is None
    assert not discord_common.staff_role_shared(guild, 'admin')
    assert not discord_common.has_staff_role(staff_member(guild, admin), 'admin')
    assert discord_common.chosen_staff_roles(GUILD_ID) == {}


def test_a_name_that_several_roles_share_gives_the_level_to_none_of_them(
    guild: MagicMock,
) -> None:
    first = make_role(guild, ADMIN_ROLE_ID, 'Admin')
    second = make_role(guild, ADMIN_ROLE_ID + 1, 'Admin')
    staff_server(guild, first, second)

    assert discord_common.staff_role(guild, 'admin') is None
    assert discord_common.staff_role_shared(guild, 'admin')
    assert not discord_common.has_staff_role(staff_member(guild, first), 'admin')
    assert not discord_common.has_staff_role(staff_member(guild, second), 'admin')
    assert not discord_common.has_staff_role(
        staff_member(guild, first, second), 'admin'
    )


def test_a_member_with_two_roles_of_the_name_gets_nothing_by_it(
    guild: MagicMock,
) -> None:
    # However the server lists its roles, the member's own are among them.
    first = make_role(guild, ADMIN_ROLE_ID, 'Admin')
    second = make_role(guild, ADMIN_ROLE_ID + 1, 'Admin')
    staff_server(guild)

    assert not discord_common.has_staff_role(
        staff_member(guild, first, second), 'admin'
    )
    assert discord_common.has_staff_role(staff_member(guild, first), 'admin')


@pytest.mark.parametrize('setting', [GUILD_ID, '@everyone'], ids=['id', 'name'])
def test_everyone_never_gives_a_staff_level(
    guild: MagicMock, monkeypatch: pytest.MonkeyPatch, setting: str | int
) -> None:
    staff_server(guild)
    monkeypatch.setattr(constants, 'TLE_MODERATOR', setting)

    assert not discord_common.has_staff_role(staff_member(guild), 'moderator')


def test_a_role_id_in_env_gives_the_level(
    guild: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = make_role(guild, ADMIN_ROLE_ID, 'Committee')
    staff_server(guild, admin, make_role(guild, ADMIN_ROLE_ID + 1, 'Committee'))
    monkeypatch.setattr(constants, 'TLE_ADMIN', ADMIN_ROLE_ID)

    assert discord_common.has_staff_role(staff_member(guild, admin), 'admin')
    assert discord_common.staff_role(guild, 'admin') is admin


def test_chosen_staff_roles_are_tles_roles(guild: MagicMock) -> None:
    me = bot_member(guild)
    chosen = {
        level: make_role(guild, CHOSEN_ROLE_ID + index, f'Chosen {level}', position=3)
        for index, level in enumerate(discord_common.STAFF_LEVELS)
    }
    choose({GUILD_ID: {level: role.id for level, role in chosen.items()}})

    # The admin and moderator roles decide what members may do, so the bot
    # gives neither; the trusted role it gives through its own commands alone.
    for level in ('admin', 'moderator'):
        problem = discord_common.grantable_problem(chosen[level], me)
        assert problem is not None and problem.kind == 'staff'
    assert discord_common.grantable_problem(chosen['trusted'], me) is None
    for role in chosen.values():
        assert discord_common.manageable_problem(role, me) == TLE_ROLE
        assert discord_common.chosen_role_problem(role, me) is not None
    assert discord_common.chosen_staff_roles(GUILD_ID) == {
        level: role.id for level, role in chosen.items()
    }


def test_a_server_forgets_no_choice_until_the_lookup_is_replaced() -> None:
    choose({GUILD_ID: {'trusted': CHOSEN_ROLE_ID}})
    assert discord_common.staff_role_setting(GUILD_ID, 'trusted') == CHOSEN_ROLE_ID

    discord_common.use_chosen_staff_roles(None)

    assert discord_common.staff_role_setting(GUILD_ID, 'trusted') == 'Trusted'


class TestBotWorksIn:
    def test_a_bot_without_access_rules_works_anywhere(self) -> None:
        bot = SimpleNamespace()

        assert discord_common.bot_works_in(bot, 1) is True

    @pytest.mark.parametrize(
        ('allowed', 'guild_id', 'works'),
        [
            (frozenset(), 1, True),
            (frozenset({1}), 1, True),
            (frozenset({1}), 2, False),
            (frozenset({1}), None, False),
            (frozenset(), None, False),
        ],
        ids=['no list', 'listed', 'unlisted', 'no server', 'no server, no list'],
    )
    def test_it_asks_the_allow_list(
        self, allowed: frozenset[int], guild_id: int | None, works: bool
    ) -> None:
        bot: Any = SimpleNamespace()
        bot.access = AccessService(bot, allowed_guilds=allowed)

        assert discord_common.bot_works_in(bot, guild_id) is works


def _not_found() -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')


class TestElsewhereRefusal:
    """Where something given in a server, such as a gitgud challenge or a
    duel, may be acted on.
    """

    HERE, THERE = 1, 2

    MEMBER, LEFT = 10, 11

    def bot(
        self,
        *,
        in_there: bool = True,
        allowed: frozenset[int] = frozenset(),
        loaded: frozenset[int] = frozenset({10}),
        fetched: BaseException | None = None,
    ):
        """The bot is in HERE and, unless not ``in_there``, in THERE, whose
        members are MEMBER. It has loaded the members ``loaded``; Discord,
        asked about another, says it isn't one, or fails with ``fetched``.
        """
        members = {self.MEMBER: object()}

        async def fetch_member(user_id: int) -> object:
            if fetched is not None:
                raise fetched
            if user_id not in members:
                raise _not_found()
            return members[user_id]

        def guild(name: str) -> SimpleNamespace:
            return SimpleNamespace(
                name=name,
                get_member=lambda user_id: (
                    members.get(user_id) if user_id in loaded else None
                ),
                fetch_member=AsyncMock(side_effect=fetch_member),
            )

        guilds = {self.HERE: guild('Here')}
        if in_there:
            guilds[self.THERE] = guild('The *Far* Club')
        bot: Any = SimpleNamespace(get_guild=guilds.get)
        bot.access = AccessService(bot, allowed_guilds=allowed)
        return bot

    async def test_in_its_own_server(self) -> None:
        assert (
            await discord_common.elsewhere_refusal(
                self.bot(), self.THERE, self.THERE, 'It', user_id=self.MEMBER
            )
            is None
        )

    @pytest.mark.parametrize(
        'allowed', [frozenset(), frozenset({1, 2})], ids=['no list', 'listed']
    )
    async def test_not_in_another_while_the_bot_works_there(
        self, allowed: frozenset[int]
    ) -> None:
        bot = self.bot(allowed=allowed)

        refusal = await discord_common.elsewhere_refusal(
            bot, self.THERE, self.HERE, 'Your duel', user_id=self.MEMBER
        )

        assert refusal == (
            r'Your duel was given in **The \*Far\* Club**. Use the command there.'
        )
        bot.get_guild(self.THERE).fetch_member.assert_not_awaited()

    @pytest.mark.parametrize(
        'bot_kwargs',
        [{'in_there': False}, {'allowed': frozenset({1})}],
        ids=['left', 'unlisted'],
    )
    async def test_anywhere_once_the_bot_no_longer_works_there(
        self, bot_kwargs: dict[str, Any]
    ) -> None:
        bot = self.bot(**bot_kwargs)

        assert (
            await discord_common.elsewhere_refusal(
                bot, self.THERE, self.HERE, 'It', user_id=self.MEMBER
            )
            is None
        )
        assert await discord_common.origin_works(bot, self.THERE, self.MEMBER) is False

    async def test_anywhere_if_given_before_servers_were_kept(self) -> None:
        bot = self.bot()

        assert (
            await discord_common.elsewhere_refusal(
                bot, None, self.HERE, 'It', user_id=self.MEMBER
            )
            is None
        )
        assert await discord_common.origin_works(bot, None, self.MEMBER) is False
        assert await discord_common.origin_works(bot, self.THERE, self.MEMBER) is True

    async def test_anywhere_for_a_member_who_left_it(self) -> None:
        bot = self.bot()

        assert (
            await discord_common.elsewhere_refusal(
                bot, self.THERE, self.HERE, 'It', user_id=self.LEFT
            )
            is None
        )
        assert await discord_common.origin_works(bot, self.THERE, self.LEFT) is False
        bot.get_guild(self.THERE).fetch_member.assert_awaited_with(self.LEFT)

    async def test_not_in_another_for_a_member_not_loaded_yet(self) -> None:
        """Just after a restart, the bot may not have loaded a server's
        members, so it asks Discord about one it hasn't.
        """
        bot = self.bot(loaded=frozenset())

        assert await discord_common.elsewhere_refusal(
            bot, self.THERE, self.HERE, 'It', user_id=self.MEMBER
        ) == (r'It was given in **The \*Far\* Club**. Use the command there.')
        assert await discord_common.origin_works(bot, self.THERE, self.MEMBER) is True

    @pytest.mark.parametrize(
        'fetched',
        [
            discord.HTTPException(
                SimpleNamespace(status=503, reason='Unavailable'), 'down'
            ),
            discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no'),
        ],
        ids=['Discord down', 'refused'],
    )
    async def test_not_in_another_when_discord_cannot_say(
        self, fetched: BaseException
    ) -> None:
        bot = self.bot(fetched=fetched)

        assert await discord_common.elsewhere_refusal(
            bot, self.THERE, self.HERE, 'It', user_id=self.LEFT
        ) == (r'It was given in **The \*Far\* Club**. Use the command there.')
        assert await discord_common.origin_works(bot, self.THERE, self.LEFT) is True


# A member typed as "": discord.py's lookup raises ValueError


@pytest.mark.parametrize(
    ('converter', 'original', 'empty'),
    [
        (commands.MemberConverter, ValueError('Cannot pass empty query string.'), True),
        (commands.MemberConverter, RuntimeError('the gateway'), False),
        (commands.UserConverter, ValueError('Cannot pass empty query string.'), False),
        (
            commands.MemberConverter(),
            ValueError('Cannot pass empty query string.'),
            False,
        ),
    ],
    ids=['an empty name', 'another failure', 'another converter', 'an instance'],
)
def test_only_an_empty_member_name_is_answered_as_one(
    converter: Any, original: Exception, empty: bool
) -> None:
    # Another failure of the lookup is unexpected, and logged.
    error = commands.ConversionError(converter, original)

    assert discord_common._empty_member_name(error) is empty


def test_an_empty_member_name_is_answered_with_what_was_typed() -> None:
    assert discord_common.EMPTY_MEMBER_MESSAGE == (
        'Name a member: give their name, mention or ID, not `""`.'
    )


# Missing permissions, and their names


@pytest.mark.parametrize(
    'kind', [discord.TextChannel, discord.Thread, discord.VoiceChannel]
)
def test_missing_permissions_are_the_names_lacking_in_their_order(
    kind: type[Any],
) -> None:
    channel = MagicMock(spec=kind)
    member = MagicMock(spec=discord.Member)
    channel.permissions_for.return_value = discord.Permissions(send_messages=True)

    missing = discord_common.missing_permissions(
        channel, member, ('view_channel', 'send_messages', 'embed_links')
    )

    assert missing == ['view_channel', 'embed_links']
    channel.permissions_for.assert_called_once_with(member)


def test_missing_permissions_are_none_when_all_are_there() -> None:
    channel = MagicMock(spec=discord.TextChannel)
    channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True
    )

    missing = discord_common.missing_permissions(
        channel, MagicMock(spec=discord.Member), ('view_channel', 'send_messages')
    )

    assert missing == []


@pytest.mark.parametrize(
    ('names', 'shown'),
    [
        ([], ''),
        (['embed_links'], 'Embed Links'),
        (['view_channel', 'embed_links'], 'View Channel and Embed Links'),
        (
            ['view_channel', 'send_messages', 'embed_links'],
            'View Channel, Send Messages and Embed Links',
        ),
    ],
)
def test_permission_names_are_joined_as_a_sentence(
    names: list[str], shown: str
) -> None:
    assert discord_common.permission_names(names) == shown


@pytest.mark.parametrize(
    ('name', 'shown'),
    [
        ('send_messages_in_threads', 'Send Messages in Threads'),
        ('manage_guild', 'Manage Server'),
        ('moderate_members', 'Timeout Members'),
        # As iterating discord.Permissions names View Channel.
        ('read_messages', 'View Channel'),
        ('view_channel', 'View Channel'),
        ('stream', 'Video'),
        ('send_polls', 'Create Polls'),
        ('use_embedded_activities', 'Use Activities'),
        ('create_instant_invite', 'Create Invite'),
        ('external_emojis', 'Use External Emojis'),
        ('read_message_history', 'Read Message History'),
    ],
)
def test_permission_names_are_discords(name: str, shown: str) -> None:
    assert discord_common.permission_names([name]) == shown


def test_mention_everyone_reads_as_one_permission_in_a_list() -> None:
    # Discord's own name for it has a comma and an 'and' of its own.
    assert discord_common.permission_names(['mention_everyone', 'mute_members']) == (
        'Mention Everyone and Mute Members'
    )


def test_every_renamed_permission_is_one() -> None:
    # A name mistyped in the map would never be used.
    renamed = discord_common._DISCORD_PERMISSION_NAMES
    assert set(renamed) <= set(discord.Permissions.VALID_FLAGS)
