"""TLE's Codeforces commands at work in the booted bot: the gitgud commands,
gimme, ranklist and ratedvc, and how their cooldowns count uses.

The bot boots as ``booting.booted`` boots it, with every extension and TLE's
own rule table, in a server with one bot channel. Commands run as discord.py
runs them: a prefix command from its message, as ``process_commands`` runs
it, and a slash command from its interaction's data, through the bot's
command tree. Failures are answered by the cog's error handler, or by the
bot's, which discord.py schedules as an event. Discord and Codeforces are
stood in for: the server, its channels, the members, messages and
interactions are mocked, posts in a channel are recorded, and Codeforces
answers without a request.
"""

import asyncio
import functools
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from tests.kcpc.component.booting import booted
from tle import constants
from tle.__main__ import TLEBot
from tle.access.settings import GuildAccess
from tle.cogs.rated_vc import RATED_VC_NAMES_TEXT, RATED_VC_NOTHING_TO_LEAVE_TEXT
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    markdown,
)
from tle.util.cache import ContestNotFound, RanklistNotMonitored
from tle.util.codeforces_api import (
    Contest,
    Member,
    Party,
    Problem,
    ProblemResult,
    RanklistRow,
    User,
)
from tle.util.ranklist import Ranklist

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
BOT_CHANNEL_ID = 1_200_000_000_000_000_001
GENERAL_ID = 1_200_000_000_000_000_020  # not a bot channel
STAFF_ID = 1_200_000_000_000_000_010
MEMBER_ID = 1_400_000_000_000_000_001
OTHER_ID = 1_400_000_000_000_000_002
BOT_USER_ID = 1_400_000_000_000_000_050
# Every member's linked handle, and its rating.
HANDLE = 'tourist'
RATING = 1500
# When a challenge was issued.
ISSUED = 1_000.0
# The reply to a gitgud command used while another of the member's is running.
RUNNING = 'You already have a gitgud command running. Try again when it finishes.'

CONTEST = Contest(
    id=1,
    name='Codeforces Round #1',
    startTimeSeconds=1_000_000,
    durationSeconds=7200,
    type='CF',
    phase='FINISHED',
    preparedBy=None,
)
# The only problem in the problem cache, at the handle's rating.
PROBLEM = Problem(
    contestId=1,
    problemsetName=None,
    index='A',
    name='Easy',
    type='PROGRAMMING',
    points=None,
    rating=RATING,
    tags=[],
)
# A contest in the bot's contest list that hasn't started.
UPCOMING = Contest(
    id=2,
    name='Codeforces Round #2',
    startTimeSeconds=4_000_000_000,
    durationSeconds=7200,
    type='CF',
    phase='BEFORE',
    preparedBy=None,
)
UNKNOWN_CONTEST_ID = 3  # not in the bot's contest list
# A finished contest in a format that the bot can't score.
IOI_CONTEST = Contest(
    id=4,
    name='Olympiad Mirror (IOI format)',
    startTimeSeconds=1_000_000,
    durationSeconds=5 * 60 * 60,
    type='IOI',
    phase='FINISHED',
    preparedBy=None,
)
# The commands of TLE's cogs that have a cooldown and take arguments.
COOLED_DOWN = [
    'upsolve',
    'gimme',
    'stalk',
    'mashup',
    'gitgud',
    'vc',
    'fullsolve',
    'teamrate',
    'ranklist',
    'ratedvc',
    'vcrating',
    'duel challenge',
    'duel rating',
    *(
        f'plot {name}'
        for name in (
            'rating',
            'extreme',
            'solved',
            'hist',
            'curve',
            'scatter',
            'cfdistrib',
            'centile',
            'howgud',
            'country',
            'visualrank',
            'speed',
        )
    ),
]
WAIT_TEXT = 'Generating ranklist, please wait...'


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles by name, and no developer role, as without a .env."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


@pytest.fixture
async def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[TLEBot]:
    """The bot with every extension, in a server with one bot channel.

    Its user database knows the handle's rating, and its problem cache holds
    PROBLEM.
    """
    async with booted(tmp_path / 'db' / 'kcpc.db') as bot:
        # Who the bot is, which discord.py learns as it logs in.
        me = MagicMock(spec=discord.ClientUser, id=BOT_USER_ID)
        monkeypatch.setattr(TLEBot, 'user', property(lambda _: me))
        settings = GuildAccess(frozenset({BOT_CHANNEL_ID}))
        await bot.access.change(GUILD_ID, lambda _: settings)
        await bot.user_db.handles.cache_cf_user(
            User(
                handle=HANDLE,
                firstName=None,
                lastName=None,
                country=None,
                city=None,
                organization=None,
                contribution=0,
                rating=RATING,
                maxRating=RATING,
                lastOnlineTimeSeconds=0,
                registrationTimeSeconds=0,
                friendOfCount=0,
                titlePhoto='https://example.com/photo.jpg',
            )
        )
        cf_cache = MagicMock()
        cf_cache.problem_cache.problems = [PROBLEM]
        cf_cache.contest_cache.get_contest.return_value = CONTEST
        cf_cache.conn.close = AsyncMock()  # the bot closes it as it stops
        bot.cf_cache = cf_cache
        yield bot


@pytest.fixture
def steps() -> list[str]:
    """What happened, in order: the answers to a slash command, and the
    requests to Codeforces.
    """
    return []


@pytest.fixture
def codeforces(
    bot: TLEBot, monkeypatch: pytest.MonkeyPatch, steps: list[str]
) -> AsyncMock:
    """Codeforces' list of a handle's submissions, answered without a
    request: there are none. Each request is logged in ``steps``.

    Every member's handle is HANDLE.
    """

    async def status(**kwargs: Any) -> list[Any]:
        steps.append('asked Codeforces')
        return []

    request = AsyncMock(side_effect=status)
    monkeypatch.setattr(cf.user, 'status', request)
    monkeypatch.setattr(cf_common, 'resolve_handles', AsyncMock(return_value=[HANDLE]))
    # For is_nonstandard_problem, which reads the cache from cf_common.
    monkeypatch.setattr(cf_common, 'cf_cache', bot.cf_cache)
    return request


@pytest.fixture
def guild() -> MagicMock:
    """The server, whose channels every member can see, and where the bot's
    typing indicator shows without a request.
    """
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    channels = {
        channel_id: MagicMock(
            spec=discord.TextChannel,
            id=channel_id,
            guild=guild,
            mention=f'<#{channel_id}>',
        )
        for channel_id in (BOT_CHANNEL_ID, GENERAL_ID, STAFF_ID)
    }
    for channel in channels.values():
        channel.permissions_for.return_value = discord.Permissions(view_channel=True)
        channel._state = SimpleNamespace(http=SimpleNamespace(send_typing=AsyncMock()))
    guild.get_channel.side_effect = channels.get
    return guild


def make_member(guild: MagicMock, member_id: int, **permissions: bool) -> MagicMock:
    """A member of ``guild`` with no role, and only the server permissions
    given.
    """
    member = MagicMock(spec=discord.Member, id=member_id, guild=guild, bot=False)
    member.mention = f'<@{member_id}>'
    member.guild_permissions = discord.Permissions(**permissions)
    member.roles = []
    return member


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Records what would be posted in a channel, for everyone to see."""
    post = AsyncMock(return_value=MagicMock(spec=discord.Message))
    monkeypatch.setattr(discord.abc.Messageable, 'send', post)
    return post


async def handled() -> None:
    """Let the events that discord.py has scheduled, such as the bot's error
    handler, run to the end.
    """
    while True:
        pending = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith('discord.py: ') and not task.done()
        ]
        if not pending:
            return
        await asyncio.wait(pending)


async def use_prefix(
    bot: TLEBot, member: MagicMock, channel_id: int, content: str
) -> None:
    """Send ``content`` as ``member`` in a channel, and wait until everything
    that it set off has run.
    """
    channel = member.guild.get_channel(channel_id)
    message = MagicMock(
        spec=discord.Message,
        content=content,
        author=member,
        channel=channel,
        guild=member.guild,
        jump_url='https://discord.com/channels/1/2/3',
        # Cooldowns count from when the message was sent.
        created_at=discord.utils.utcnow(),
        edited_at=None,
    )
    message.mentions = []
    # The typing indicator keeps itself going in a task on the bot's loop.
    message._state = SimpleNamespace(loop=asyncio.get_running_loop())
    ctx = await bot.get_context(message)
    await bot.invoke(ctx)
    await handled()


def _whom(ephemeral: bool) -> str:
    return 'privately' if ephemeral else 'publicly'


def _logged(steps: list[str], what: str) -> Callable[..., Awaitable[Any]]:
    """An answer to an interaction that logs ``what`` was done, and for whom."""

    async def answer(*args: Any, ephemeral: bool = False, **kwargs: Any) -> Any:
        steps.append(f'{what} {_whom(ephemeral)}')
        return MagicMock(resource=MagicMock(spec=discord.InteractionMessage))

    return answer


class Response:
    """Stands in for an interaction's response, which is done once anything
    answers it.
    """

    def __init__(self, steps: list[str]) -> None:
        self.done = False
        self.send_message = AsyncMock(side_effect=self._done(steps, 'answered'))
        self.defer = AsyncMock(side_effect=self._done(steps, 'deferred'))

    def is_done(self) -> bool:
        return self.done

    def _done(self, steps: list[str], what: str) -> Callable[..., Awaitable[Any]]:
        answer = _logged(steps, what)

        async def respond(*args: Any, **kwargs: Any) -> Any:
            self.done = True
            return await answer(*args, **kwargs)

        return respond


async def use_slash(
    bot: TLEBot, member: MagicMock, channel_id: int, name: str, steps: list[str]
) -> MagicMock:
    """Use the top-level slash command ``name``, without options, as ``member``
    in a channel, through the bot's command tree. Its answers are logged in
    ``steps``. Returns its interaction, once everything that it set off has
    run.
    """
    channel = member.guild.get_channel(channel_id)
    data: dict[str, Any] = {'type': 1, 'name': name, 'options': []}
    interaction = MagicMock(spec=discord.Interaction, client=bot)
    interaction.type = discord.InteractionType.application_command
    interaction.guild_id = GUILD_ID
    interaction.user = member
    interaction.channel = channel
    interaction.data = data
    interaction.command_failed = False
    # What a real interaction works out from its data.
    command, options = bot.tree._get_app_command_options(data)
    interaction.command = command
    interaction.namespace = app_commands.Namespace(interaction, {}, options)
    # discord.py makes the context's message up from the interaction, and
    # cooldowns count from when it was sent.
    interaction.message = MagicMock(
        spec=discord.Message,
        guild=member.guild,
        author=member,
        channel=channel,
        created_at=discord.utils.utcnow(),
        edited_at=None,
    )
    interaction.is_expired.return_value = False
    interaction.response = Response(steps)
    interaction.followup.send = AsyncMock(side_effect=_logged(steps, 'followed up'))

    await bot.tree._call(interaction)
    await handled()
    return interaction


# The 3-second limit: gitgud defers its answer before asking Codeforces.


async def test_outside_the_bot_channels_gitgud_answers_only_the_member(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    steps: list[str],
    posted: AsyncMock,
) -> None:
    member = make_member(guild, MEMBER_ID)

    interaction = await use_slash(bot, member, GENERAL_ID, 'gitgud', steps)

    assert steps == ['deferred privately', 'asked Codeforces', 'followed up privately']
    followup = interaction.followup.send.await_args.kwargs
    assert followup['content'] == f'Challenge problem for `{HANDLE}`'
    posted.assert_not_awaited()


async def test_in_a_bot_channel_gitgud_answers_everyone(
    bot: TLEBot, guild: MagicMock, codeforces: AsyncMock, steps: list[str]
) -> None:
    member = make_member(guild, MEMBER_ID)

    await use_slash(bot, member, BOT_CHANNEL_ID, 'gitgud', steps)

    assert steps == ['deferred publicly', 'asked Codeforces', 'followed up publicly']


# One gitgud command at a time.


async def test_gotgud_while_gitgud_runs_tells_the_member_why_it_did_nothing(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    steps: list[str],
    posted: AsyncMock,
) -> None:
    member = make_member(guild, MEMBER_ID)
    asked, release = asyncio.Event(), asyncio.Event()

    async def slow_status(**kwargs: Any) -> list[Any]:
        asked.set()
        await release.wait()
        return []

    codeforces.side_effect = slow_status
    running = asyncio.create_task(use_slash(bot, member, BOT_CHANNEL_ID, 'gitgud', []))
    await asked.wait()
    try:
        interaction = await use_slash(bot, member, BOT_CHANNEL_ID, 'gotgud', steps)
    finally:
        release.set()
        await running

    # Privately, even in a bot channel: only the member needs to know.
    assert steps == ['answered privately']
    embed = interaction.response.send_message.await_args.kwargs['embed']
    assert embed.description == RUNNING
    posted.assert_not_awaited()


# Cooldowns.


async def test_gimme_again_within_10_seconds_says_when_it_works_again(
    bot: TLEBot, guild: MagicMock, codeforces: AsyncMock, posted: AsyncMock
) -> None:
    member = make_member(guild, MEMBER_ID)

    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gimme')
    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gimme')
    # Each member has a cooldown of their own.
    await use_prefix(bot, make_member(guild, OTHER_ID), BOT_CHANNEL_ID, ';gimme')

    first, again, other = (call.kwargs for call in posted.await_args_list)
    assert first['content'] == other['content'] == f'Recommended problem for `{HANDLE}`'
    assert re.fullmatch(
        r'You can use `;gimme` again in \d+ seconds?\.', again['embed'].description
    )
    # Gone once gimme works again.
    assert 0 < again['delete_after'] <= 10
    assert codeforces.await_count == 2


# A cooldown counts a use once its arguments are parsed, and a refusal that
# comes before any request to Codeforces gives the use back: a mistake costs
# no wait.


def texts(posted: AsyncMock) -> list[str | None]:
    """What each post said: its text, or else its embed's description."""
    found: list[str | None] = []
    for call in posted.await_args_list:
        text = call.kwargs.get('content')
        embed = call.kwargs.get('embed')
        if text is None and embed is not None:
            text = embed.description
        found.append(text)
    return found


def standings() -> Ranklist:
    """CONTEST's standings, in which HANDLE solved PROBLEM."""
    party = Party(
        contestId=CONTEST.id,
        members=[Member(handle=HANDLE)],
        participantType='CONTESTANT',
        teamId=None,
        teamName=None,
        ghost=False,
        room=None,
        startTimeSeconds=None,
    )
    result = ProblemResult(
        points=1.0,
        penalty=None,
        rejectedAttemptCount=0,
        type='FINAL',
        bestSubmissionTimeSeconds=600,
    )
    row = RanklistRow(
        party=party, rank=1, points=1.0, penalty=0, problemResults=[result]
    )
    return Ranklist(CONTEST, [PROBLEM], [row], 0.0, is_rated=False)


@pytest.fixture
def contests(bot: TLEBot) -> None:
    """The bot's Codeforces contest list: CONTEST, whose standings the cache
    keeps, UPCOMING and IOI_CONTEST.
    """
    known = {contest.id: contest for contest in (CONTEST, UPCOMING, IOI_CONTEST)}

    def get_contest(contest_id: int) -> Contest:
        if contest_id not in known:
            raise ContestNotFound(contest_id)
        return known[contest_id]

    def get_ranklist(contest: Contest, show_official: bool) -> Ranklist:
        if contest != CONTEST:
            raise RanklistNotMonitored(contest)
        return standings()

    bot.cf_cache.contest_cache.get_contest.side_effect = get_contest
    bot.cf_cache.ranklist_cache.get_ranklist.side_effect = get_ranklist


async def test_every_cooldown_of_tle_s_commands_counts_parsed_uses_only(
    bot: TLEBot,
) -> None:
    # A command without parameters has nothing to parse.
    cooled_down = {
        command.qualified_name: command.cooldown_after_parsing
        for command in bot.walk_commands()
        if command.cooldown is not None
        and command.clean_params
        and type(command.cog).__module__.startswith('tle.cogs.')
    }

    assert cooled_down == dict.fromkeys(COOLED_DOWN, True)


@pytest.mark.parametrize(
    ('typed', 'refusal'),
    [
        (';gitgud soon', 'Converting to "int" failed for parameter "delta".'),
        (';gitgud 50', 'Delta must be a multiple of 100.'),
        (';gitgud 400', 'Delta must range from -300 to 300.'),
    ],
    ids=['not a number', 'not a multiple of 100', 'out of range'],
)
async def test_a_mistyped_gitgud_costs_no_wait(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    typed: str,
    refusal: str,
) -> None:
    member = make_member(guild, MEMBER_ID)

    await use_prefix(bot, member, BOT_CHANNEL_ID, typed)
    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gitgud')

    assert texts(posted) == [refusal, f'Challenge problem for `{HANDLE}`']
    codeforces.assert_awaited_once()


async def test_gitgud_while_a_challenge_is_active_costs_no_wait(
    bot: TLEBot, guild: MagicMock, codeforces: AsyncMock, posted: AsyncMock
) -> None:
    member = make_member(guild, MEMBER_ID)
    await bot.user_db.gitgud.new_challenge(
        MEMBER_ID, ISSUED, PROBLEM, 0, guild_id=None, handle=None
    )

    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gitgud')
    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gitgud')

    # The second used to get "You can use `;gitgud` again in 10 seconds."
    active = f'You have an active challenge Easy at {cf.CONTEST_BASE_URL}1/problem/A'
    assert texts(posted) == [active, active]
    codeforces.assert_not_awaited()


async def test_slash_gitgud_while_a_challenge_is_active_costs_no_wait(
    bot: TLEBot, guild: MagicMock, codeforces: AsyncMock, steps: list[str]
) -> None:
    member = make_member(guild, MEMBER_ID)
    await bot.user_db.gitgud.new_challenge(
        MEMBER_ID, ISSUED, PROBLEM, 0, guild_id=None, handle=None
    )

    first = await use_slash(bot, member, BOT_CHANNEL_ID, 'gitgud', steps)
    again = await use_slash(bot, member, BOT_CHANNEL_ID, 'gitgud', steps)

    active = f'You have an active challenge Easy at {cf.CONTEST_BASE_URL}1/problem/A'
    for interaction in (first, again):
        embed = interaction.response.send_message.await_args.kwargs['embed']
        assert embed.description == active
    assert steps == ['answered privately', 'answered privately']
    codeforces.assert_not_awaited()


@pytest.mark.usefixtures('codeforces', 'contests')
@pytest.mark.parametrize(
    ('typed', 'refusal'),
    [
        (';ranklist', 'contest_id is a required argument that is missing.'),
        (';ranklist soon', 'Converting to "int" failed for parameter "contest_id".'),
        (
            f';ranklist {UNKNOWN_CONTEST_ID}',
            f'Contest with ID `{UNKNOWN_CONTEST_ID}` not found',
        ),
        (f';ranklist {UPCOMING.id}', f"`{UPCOMING.name}` hasn't started yet."),
    ],
    ids=['no contest', 'not a number', 'an unknown contest', 'not started'],
)
async def test_a_mistaken_ranklist_leaves_the_server_s_turn_to_the_others(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock, typed: str, refusal: str
) -> None:
    # Its cooldown is the whole server's: one member's mistake used to hold
    # everyone back for 30 seconds.
    member, other = make_member(guild, MEMBER_ID), make_member(guild, OTHER_ID)

    await use_prefix(bot, member, BOT_CHANNEL_ID, typed)
    assert texts(posted)[-1] == refusal
    posted.reset_mock()
    await use_prefix(bot, other, BOT_CHANNEL_ID, f';ranklist {CONTEST.id}')
    # A ranklist shown counts, for everyone.
    await use_prefix(bot, member, BOT_CHANNEL_ID, f';ranklist {CONTEST.id}')

    shown = texts(posted)
    assert shown[0] == WAIT_TEXT
    assert [text for text in shown if text and HANDLE in text]  # the standings
    assert re.fullmatch(
        r'You can use `;ranklist` again in \d+ seconds?\.', shown[-1] or ''
    )


@pytest.mark.usefixtures('codeforces', 'contests')
async def test_ratedvc_refused_before_it_asks_codeforces_costs_no_wait(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Too few contestants were rated for a rated virtual contest.
    rating_changes = AsyncMock(return_value=[])
    monkeypatch.setattr(cf.contest, 'ratingChanges', rating_changes)
    member = make_member(guild, MEMBER_ID)
    ratedvc = f';ratedvc {CONTEST.id}'

    await use_prefix(bot, member, BOT_CHANNEL_ID, ratedvc)
    await bot.user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, GENERAL_ID)
    await use_prefix(bot, member, BOT_CHANNEL_ID, ratedvc)
    await bot.user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    # Members join by pressing Join: names are refused.
    await use_prefix(bot, member, BOT_CHANNEL_ID, f'{ratedvc} <@{OTHER_ID}>')
    await use_prefix(bot, member, BOT_CHANNEL_ID, f';ratedvc {UNKNOWN_CONTEST_ID}')
    # The bot couldn't score it.
    await use_prefix(bot, member, BOT_CHANNEL_ID, f';ratedvc {IOI_CONTEST.id}')
    rating_changes.assert_not_awaited()
    # This one asks Codeforces, so it counts.
    await use_prefix(bot, member, BOT_CHANNEL_ID, ratedvc)
    await use_prefix(bot, member, BOT_CHANNEL_ID, ratedvc)

    *refusals, cooldown = texts(posted)
    assert refusals == [
        'There is no rated virtual contest channel yet. Ask an admin to set one.',
        f'Use this command in <#{GENERAL_ID}>, the rated virtual contest channel.',
        RATED_VC_NAMES_TEXT,
        f'Contest with ID `{UNKNOWN_CONTEST_ID}` not found',
        f"`{IOI_CONTEST.name}` can't be a rated virtual contest: the bot scores "
        'only contests in Codeforces or ICPC format.',
        f"`{CONTEST.name}` can't be a rated virtual contest: fewer than 50 "
        "contestants were rated in it, or its rating changes aren't out yet.",
    ]
    assert re.fullmatch(
        r'You can use `;ratedvc` again in \d+ seconds?\.', cooldown or ''
    )
    rating_changes.assert_awaited_once_with(contest_id=CONTEST.id)


@pytest.mark.usefixtures('codeforces', 'contests')
async def test_ratedvc_with_a_contest_posts_its_sign_up(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    rated = [MagicMock() for _ in range(50)]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=rated))
    await bot.user_db.rated_vcs.set_rated_vc_channel(GUILD_ID, BOT_CHANNEL_ID)
    member = make_member(guild, MEMBER_ID)

    await use_prefix(bot, member, BOT_CHANNEL_ID, f';ratedvc {CONTEST.id}')

    posted.assert_awaited_once()
    view = posted.await_args.kwargs['view']
    assert [item.label for item in view.children] == ['Join', 'Leave']
    cog = bot.get_cog('RatedVc')
    await cog.cog_unload()  # its sign-up ends with the test


async def test_ratedvc_leave_runs_its_subcommand_at_no_cost(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock
) -> None:
    member = make_member(guild, MEMBER_ID)

    # Not taken for a contest id, and without a cooldown.
    await use_prefix(bot, member, BOT_CHANNEL_ID, ';ratedvc leave')
    await use_prefix(bot, member, BOT_CHANNEL_ID, ';ratedvc leave')

    assert texts(posted) == [RATED_VC_NOTHING_TO_LEAVE_TEXT] * 2


# _nogud: the access rules decide who may use it, and a member without a
# challenge gets a reason.


async def test_an_admin_without_tle_s_roles_can_skip_a_member_s_challenge(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock
) -> None:
    admin = make_member(guild, MEMBER_ID, manage_guild=True)
    guild.get_member.side_effect = {OTHER_ID: make_member(guild, OTHER_ID)}.get
    await bot.user_db.gitgud.new_challenge(
        OTHER_ID, ISSUED, PROBLEM, 0, guild_id=GUILD_ID, handle='Other'
    )

    await use_prefix(bot, admin, BOT_CHANNEL_ID, f';_nogud <@{OTHER_ID}>')

    posted.assert_awaited_once()
    assert posted.await_args.kwargs['content'] == 'Challenge skip forced.'
    assert await bot.user_db.gitgud.check_challenge(OTHER_ID) is None


async def test_skipping_the_challenge_of_a_member_without_one_says_so(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock
) -> None:
    admin = make_member(guild, MEMBER_ID, manage_guild=True)
    guild.get_member.side_effect = {OTHER_ID: make_member(guild, OTHER_ID)}.get

    await use_prefix(bot, admin, BOT_CHANNEL_ID, f';_nogud <@{OTHER_ID}>')

    posted.assert_awaited_once()
    embed = posted.await_args.kwargs['embed']
    assert embed.description == f'<@{OTHER_ID}> has no gitgud challenge to skip.'


# gitlog: each challenge's problem, among those of one name.


async def test_gitlog_shows_the_problem_of_each_challenge_s_contest(
    bot: TLEBot, guild: MagicMock, posted: AsyncMock
) -> None:
    from tle.util.cache.problem import ProblemCache

    first = PROBLEM._replace(name='Game')
    second = PROBLEM._replace(contestId=2, index='B', name='Game', rating=2100)
    cache = ProblemCache(MagicMock())
    cache._set([first, second], {(1, 'A'): first, (2, 'B'): second})
    bot.cf_cache.problem_cache = cache
    member = make_member(guild, MEMBER_ID)
    member.display_name = 'Alice'
    await bot.user_db.gitgud.new_challenge(
        MEMBER_ID, ISSUED, second, 0, guild_id=None, handle=None
    )

    await use_prefix(bot, member, BOT_CHANNEL_ID, ';gitlog')

    posted.assert_awaited_once()
    description = posted.await_args.kwargs['embed'].description
    assert f'[Game]({second.url})' in description
    assert '[2100]' in description


# Arguments a command can't use: answered to the member, as they are read and
# before Codeforces is asked, so the use costs no wait. Nothing reaches the
# log, whose errors the logging cog posts in the log channel.


def errors_logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def codeforces_user(handle: str, rating: int = RATING) -> User:
    return User(
        handle=handle,
        firstName=None,
        lastName=None,
        country=None,
        city=None,
        organization=None,
        contribution=0,
        rating=rating,
        maxRating=rating,
        lastOnlineTimeSeconds=0,
        registrationTimeSeconds=0,
        friendOfCount=0,
        titlePhoto='https://example.com/photo.jpg',
    )


RATING_RULE = 'Give a rating that is a multiple of 100 from 800 to 3500.'
EMPTY_TAG = 'Problem tag cannot be empty.'


@pytest.mark.parametrize(
    ('typed', 'refusal'),
    [
        (';gimme +', EMPTY_TAG),
        (';gimme ~', EMPTY_TAG),
        (';gimme 1850', RATING_RULE),
        (';gimme 99999', RATING_RULE),
        (';mashup ~', EMPTY_TAG),
        (';stalk r>=abc', '`r>=abc` is an invalid rating argument'),
        (';stalk d>=1969', '`1969` is an invalid date argument'),
        (';plot solved r>=²', '`r>=²` is an invalid rating argument'),
        (';plot solved +', EMPTY_TAG),
        (
            ';plot hist phase_days=x',
            '`phase_days=x`: give a whole number from 1 to 10000.',
        ),
        (
            ';plot hist phase_days=1000000000',
            '`phase_days=1000000000`: give a whole number from 1 to 10000.',
        ),
        (';plot scatter b=x', '`b=x`: give a whole number from 1 to 1000.'),
        (';plot scatter s=', '`s=`: give a whole number from 1 to 100.'),
        (';plot speed s=²', '`s=²`: give a whole number from 1 to 100.'),
        (';plot speed s=1000', '`s=1000`: give a whole number from 1 to 100.'),
        (';plot speed s=101', '`s=101`: give a whole number from 1 to 100.'),
        (';plot scatter s=0', '`s=0`: give a whole number from 1 to 100.'),
        (';plot scatter b=0', '`b=0`: give a whole number from 1 to 1000.'),
        (';plot scatter b=1001', '`b=1001`: give a whole number from 1 to 1000.'),
        (
            ';plot hist phase_days=0',
            '`phase_days=0`: give a whole number from 1 to 10000.',
        ),
        (
            ';plot hist phase_days=10001',
            '`phase_days=10001`: give a whole number from 1 to 10000.',
        ),
        (';teamrate tourist*1001', 'Count a player at most 1000 times.'),
        (';teamrate tourist*x', "Can't multiply by non-integer"),
    ],
)
async def test_an_argument_a_command_cannot_use_is_answered_and_costs_no_wait(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    typed: str,
    refusal: str,
) -> None:
    member = make_member(guild, MEMBER_ID)

    await use_prefix(bot, member, BOT_CHANNEL_ID, typed)
    await use_prefix(bot, member, BOT_CHANNEL_ID, typed)

    assert texts(posted) == [refusal, refusal]
    codeforces.assert_not_awaited()
    assert errors_logged(caplog) == []


@pytest.mark.parametrize(
    ('name', 'ignored'),
    [
        ('gimme', '""'),
        ('gimme', '²'),  # no rating, as isdigit would have it
        ('mashup', '""'),
        ('vc', '""'),
        ('fullsolve', '""'),
        ('stalk', '""'),
    ],
)
async def test_an_empty_or_odd_argument_is_ignored(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    ignored: str,
) -> None:
    monkeypatch.setattr(
        cf.user, 'info', AsyncMock(return_value=[codeforces_user(HANDLE)])
    )
    bot.cf_cache.problemset_cache.get_problem_counts = AsyncMock(return_value={})

    # Each by a member of their own, whom no cooldown holds back.
    await use_prefix(bot, make_member(guild, MEMBER_ID), BOT_CHANNEL_ID, f';{name}')
    await use_prefix(
        bot, make_member(guild, OTHER_ID), BOT_CHANNEL_ID, f';{name} {ignored}'
    )

    without, ignoring = texts(posted)
    assert ignoring == without
    # Not taken for a handle either.
    for call in cf_common.resolve_handles.await_args_list:  # type: ignore[attr-defined]
        assert '' not in list(call.args[2])
    assert errors_logged(caplog) == []


@pytest.mark.parametrize(
    ('typed', 'refusal'),
    [
        (';stalk !', 'Unable to convert `!` to a server member'),
        (';plot rating !', 'Unable to convert `!` to a server member'),
        (';plot extreme tourist Petr', 'Number of handles must be between 1 and 1'),
        (
            ';plot cfdistrib log active 9223372036854775808',
            'Give a number from 0 to 1000.',
        ),
        (';teamrate tourist*' + '9' * 309, 'Count a player at most 1000 times.'),
    ],
)
async def test_a_name_or_number_a_command_cannot_use_is_answered(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    typed: str,
    refusal: str,
) -> None:
    asked = AsyncMock()
    for name in ('status', 'rating', 'info'):
        monkeypatch.setattr(cf.user, name, asked)

    await use_prefix(bot, make_member(guild, MEMBER_ID), BOT_CHANNEL_ID, typed)

    assert texts(posted) == [refusal]
    asked.assert_not_awaited()
    assert errors_logged(caplog) == []


@pytest.mark.parametrize('handle', ['???', '\N{SLIGHTLY SMILING FACE}', 'a,b'])
async def test_teamrate_refuses_a_handle_codeforces_would_change(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    handle: str,
) -> None:
    # Codeforces would drop the characters and answer for fewer users.
    asked = AsyncMock()
    monkeypatch.setattr(cf, '_query_api', asked)

    await use_prefix(
        bot,
        make_member(guild, MEMBER_ID),
        BOT_CHANNEL_ID,
        f';teamrate tourist {handle}',
    )

    assert texts(posted) == [f'`{handle}` is not a valid Codeforces handle']
    asked.assert_not_awaited()
    assert errors_logged(caplog) == []


async def test_visualrank_with_no_change_in_its_view_is_answered(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Each member here moved by more than 250, as in a newcomer's first
    # contest, which divided by no points at all.
    await bot.user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'newcomer')
    changes = [
        cf.RatingChange(
            contestId=1950,
            contestName='Codeforces Round',
            handle='newcomer',
            rank=1,
            ratingUpdateTimeSeconds=1_700_000_000,
            oldRating=0,
            newRating=500,
        )
    ]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=changes))
    monkeypatch.setattr(cf_common, 'resolve_handles', AsyncMock(return_value=[]))

    await use_prefix(
        bot,
        make_member(guild, MEMBER_ID),
        BOT_CHANNEL_ID,
        ';plot visualrank 1950 +server',
    )

    assert texts(posted) == [
        'No rating change in `Codeforces Round` is within -250 to +250, the '
        "plot's view. Name a handle to widen the view to its change."
    ]
    assert errors_logged(caplog) == []


@pytest.mark.parametrize('typed', ['tourist;Petr', 'tourist;zz_no_such_user'])
async def test_unmagic_debug_with_a_handle_codeforces_would_split_is_answered(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    typed: str,
) -> None:
    # Codeforces reads ; as between handles, so it answered for two users.
    await bot.access.change(
        GUILD_ID,
        lambda _: GuildAccess(frozenset({BOT_CHANNEL_ID}), staff_channel=STAFF_ID),
    )
    asked = AsyncMock()
    monkeypatch.setattr(cf, '_query_api', asked)
    moderator = make_member(guild, MEMBER_ID, manage_guild=True)

    await use_prefix(bot, moderator, STAFF_ID, f';handle unmagic_debug {typed}')

    assert texts(posted) == [f'`{typed}` is not a valid Codeforces handle']
    asked.assert_not_awaited()
    assert errors_logged(caplog) == []


@pytest.mark.parametrize(
    'typed', [';duel challenge ""', ';plot howgud ""', ';handle get ""', ';vcrating ""']
)
async def test_an_empty_member_name_is_answered(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    caplog: pytest.LogCaptureFixture,
    typed: str,
) -> None:
    # discord.py asks Discord for the members of that name, and Discord's
    # library refuses to search for an empty one with ValueError.
    guild.get_member_named.return_value = None
    guild.query_members = functools.partial(discord.Guild.query_members, guild)

    await use_prefix(bot, make_member(guild, MEMBER_ID), BOT_CHANNEL_ID, typed)

    assert texts(posted) == [discord_common.EMPTY_MEMBER_MESSAGE]
    assert errors_logged(caplog) == []


async def test_gimme_names_each_matched_tag_once(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Typed tags that match the same tag of the problem, many times over,
    # made the field longer than Discord takes.
    bot.cf_cache.problem_cache.problems = [
        PROBLEM._replace(tags=['math', 'data structures'])
    ]
    typed = ' '.join(['+a'] * 200 + ['+ma', '+mat', '+dat'])

    await use_prefix(
        bot, make_member(guild, MEMBER_ID), BOT_CHANNEL_ID, f';gimme {typed}'
    )

    [field] = [
        field
        for field in posted.await_args.kwargs['embed'].fields
        if field.name == 'Matched tags'
    ]
    assert sorted(field.value.split(', ')) == ['data structures', 'math']
    assert errors_logged(caplog) == []


async def test_mashup_leaves_out_problems_with_no_rating(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # An unrated problem in the cache made the rating comparison fail.
    rated = [PROBLEM._replace(index=index, name=f'Rated {index}') for index in 'ABCD']
    unrated = PROBLEM._replace(index='E', name='Unrated', rating=None)
    bot.cf_cache.problem_cache.problems = [unrated, *rated]
    monkeypatch.setattr(
        cf.user, 'info', AsyncMock(return_value=[codeforces_user(HANDLE)])
    )

    await use_prefix(bot, make_member(guild, MEMBER_ID), BOT_CHANNEL_ID, ';mashup')

    listed = posted.await_args.kwargs['embed'].description
    assert 'Unrated' not in listed
    assert all(f'Rated {index}' in listed for index in 'ABCD')
    assert errors_logged(caplog) == []


@pytest.mark.parametrize(
    ('backslash_at', 'kept'),
    # Escaped, the title's 255th character is the backslash before an _,
    # which must not be left to escape the ellipsis; or the _ it escapes,
    # which keeps it.
    [(254, 254), (253, 255)],
)
async def test_teamrate_cuts_a_long_title_to_what_discord_takes(
    bot: TLEBot,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    backslash_at: int,
    kept: int,
) -> None:
    handles = [f'contestant_number_{n:02}' for n in range(30)]
    while markdown.escape(', '.join(handles))[backslash_at] != '\\':
        handles[0] = 'x' + handles[0]

    async def info(handles: list[str]) -> list[User]:
        return [codeforces_user(handle) for handle in handles]

    monkeypatch.setattr(cf.user, 'info', info)

    await use_prefix(
        bot,
        make_member(guild, MEMBER_ID),
        BOT_CHANNEL_ID,
        ';teamrate ' + ' '.join(handles),
    )

    title = posted.await_args.kwargs['embed'].title
    assert title == markdown.escape(', '.join(handles))[:kept] + '…'
    assert len(title) <= 256
    assert errors_logged(caplog) == []


async def test_plot_speed_scatter_with_no_solve_draws_the_plot(
    bot: TLEBot,
    guild: MagicMock,
    codeforces: AsyncMock,
    posted: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # +practice leaves no solve whose time can be worked out.
    await use_prefix(
        bot,
        make_member(guild, MEMBER_ID),
        BOT_CHANNEL_ID,
        ';plot speed +scatter +practice',
    )

    assert 'file' in posted.await_args.kwargs
    assert errors_logged(caplog) == []
