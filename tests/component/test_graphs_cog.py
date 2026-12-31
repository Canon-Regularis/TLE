"""Tests for the plot commands (tle.cogs.graphs).

They cover how often each plot can be used, the slow plots of rating
distributions answering slash commands in time, the plots of a server that has
nothing to plot yet, and the help of the plot group. The cog is real, on a bot
of its own, and so is the user database, in memory. Every plot is also drawn
from small data that stands in for Codeforces, and each says so when it has
nothing to plot. Most tests call a command's
callback, as discord.py does once it has checked and parsed the command, with a
real ``TLEContext``: a slash command's belongs to a mocked interaction, whose
deferral the tests see, and a prefix command's to a mocked channel, whose
typing indicator they see. The cooldown tests prepare each command as
discord.py does before it runs one.
"""

import asyncio
import contextlib
import inspect
import re
import threading
import warnings
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import matplotlib
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView
from matplotlib.axes import Axes
from matplotlib.colors import to_rgba
from matplotlib.figure import Figure
from matplotlib.lines import Line2D

from tests.waiting import until_set
from tle.access.context import TLEContext
from tle.access.help import describe_cooldown, split_help
from tle.access.rules import Decision, Effective, Outcome, Where, Who
from tle.access.service import cache_decision
from tle.cogs import contests, duel, graphs, rated_vc
from tle.cogs.graphs import (
    EXTREMES_LEFT_OUT_NOTE,
    EXTREMES_LEFT_OUT_ONE_NOTE,
    NO_COUNTRIES_MESSAGE,
    NO_EXTREMES_MESSAGE,
    NO_GITGUD_MESSAGE,
    NO_PEAKS_MESSAGE,
    NO_PROBLEMS_MESSAGE,
    NO_RATED_EXTREMES_MESSAGE,
    NO_RATED_MEMBERS_MESSAGE,
    NO_RATINGS_MESSAGE,
    NO_VISUALRANK_POINTS_MESSAGE,
    PLOT_COOLDOWN_SECONDS,
    GraphCogError,
    Graphs,
)
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    graph_common as gc,
)
from tle.util.cache import ContestNotFound
from tle.util.db.user_db_conn import UserDbConn

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
CHANNEL_ID = 1_200_000_000_000_000_001
MEMBER_ID = 1_400_000_000_000_000_001
OTHER_MEMBER_ID = 1_400_000_000_000_000_002
LEFT_MEMBER_ID = 1_400_000_000_000_000_003
TYPO_MEMBER_ID = 1_400_000_000_000_000_004  # who mistypes a plot
# When the commands are used: the cooldown tests use them all at once.
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)

PLOTS = [
    'rating',
    'extreme',
    'solved',
    'hist',
    'curve',
    'scatter',
    'distrib',
    'cfdistrib',
    'centile',
    'howgud',
    'country',
    'visualrank',
    'speed',
]
EVERYONE_IN_BOT_CHANNELS = Effective(frozenset({Who.EVERYONE}), Where.BOT)
SERVER_TITLE = 'Rating distribution of server members'


class GraphsBot(commands.Bot):
    """A bot with what the plots read, as TLEBot has it."""

    user_db: Any
    cf_cache: Any


@pytest.fixture
async def bot(user_db: UserDbConn) -> AsyncIterator[GraphsBot]:
    """A bot with the plot commands, the user database and a stand-in for the
    Codeforces cache.
    """
    bot = GraphsBot(command_prefix=';', intents=discord.Intents.none())
    bot.user_db = user_db
    bot.cf_cache = MagicMock()
    await bot.add_cog(Graphs(bot))
    yield bot
    await bot.close()


@pytest.fixture
def cog(bot: GraphsBot) -> Graphs:
    found = bot.get_cog('Graphs')
    assert isinstance(found, Graphs)
    return found


@pytest.fixture
def events() -> list[str]:
    """What reached Discord or the data, in order."""
    return []


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Records what would be posted in a channel, for everyone to see."""
    post = AsyncMock(return_value=MagicMock(spec=discord.Message))
    monkeypatch.setattr(discord.abc.Messageable, 'send', post)
    return post


def make_member(member_id: int = MEMBER_ID) -> MagicMock:
    """A member with no role."""
    member = MagicMock(spec=discord.Member, id=member_id)
    member.roles = []
    return member


@pytest.fixture
def guild() -> MagicMock:
    """The server, whose members are MEMBER_ID and OTHER_MEMBER_ID; the member
    LEFT_MEMBER_ID has left it.
    """
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    members = {
        member_id: make_member(member_id) for member_id in (MEMBER_ID, OTHER_MEMBER_ID)
    }
    guild.get_member.side_effect = members.get
    return guild


class Response:
    """Stands in for an interaction's response, which is done once anything
    answers or defers it; deferring it counts as an event.
    """

    def __init__(self, events: list[str]) -> None:
        self.done = False
        self.events = events
        self.send_message = AsyncMock(side_effect=self._answer)
        self.defer = AsyncMock(side_effect=self._defer)

    def is_done(self) -> bool:
        return self.done

    async def _answer(self, **kwargs: Any) -> Any:
        self.done = True
        return MagicMock(resource=MagicMock(spec=discord.InteractionMessage))

    async def _defer(self, **kwargs: Any) -> None:
        self.done = True
        self.events.append('deferred')


def make_context(
    bot: GraphsBot,
    guild: MagicMock,
    name: str,
    events: list[str],
    *,
    slash: bool,
    private: bool = False,
) -> TLEContext:
    """A context of command ``name``, used by MEMBER_ID in a channel.

    With ``slash``, it belongs to an interaction, and the access check decided
    that it answers only the member with ``private``, or the whole channel.
    Without it, it belongs to a message, whose channel sends a typing
    indicator as an event.
    """
    command = bot.get_command(name)
    assert command is not None
    author = guild.get_member(MEMBER_ID)
    channel = MagicMock(spec=discord.TextChannel, id=CHANNEL_ID, guild=guild)

    async def typing(channel_id: int) -> None:
        events.append('typing')

    channel._state.http.send_typing = AsyncMock(side_effect=typing)
    message = MagicMock(spec=discord.Message, guild=guild, author=author)
    message.channel = channel
    # The typing indicator keeps itself going in a task on the bot's loop.
    message._state.loop = asyncio.get_running_loop()
    interaction = None
    if slash:
        interaction = MagicMock(spec=discord.Interaction, client=bot)
        interaction.is_expired.return_value = False
        interaction.response = Response(events)
        interaction.followup.send = AsyncMock(
            return_value=MagicMock(spec=discord.WebhookMessage)
        )
    ctx = TLEContext(
        message=message,
        bot=bot,
        view=StringView(''),
        prefix='/' if slash else ';',
        command=command,
        invoked_with=command.name,
        interaction=interaction,
    )
    if interaction is not None:
        interaction._baton = ctx
        outcome = Outcome.PRIVATE if private else Outcome.PUBLIC
        cache_decision(ctx, Decision(outcome, EVERYONE_IN_BOT_CHANNELS, slash=True))
    return ctx


def followups(ctx: TLEContext) -> AsyncMock:
    assert ctx.interaction is not None
    send = ctx.interaction.followup.send
    assert isinstance(send, AsyncMock)
    return send


def response(ctx: TLEContext) -> Response:
    assert ctx.interaction is not None
    answer = ctx.interaction.response
    assert isinstance(answer, Response)
    return answer


def recorded(
    events: list[str], name: str, read: Callable[..., Any]
) -> Callable[..., Any]:
    """``read``, which counts as the event ``name`` when it is called."""

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        events.append(name)
        return await read(*args, **kwargs)

    return wrapper


async def link(
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    member_id: int,
    handle: str,
    **fields: Any,
) -> None:
    """Link ``handle`` to member ``member_id``, its Codeforces user being
    ``fields``.
    """
    await user_db.handles.set_handle(member_id, GUILD_ID, handle)
    await user_db.handles.cache_cf_user(make_user(handle=handle, **fields))


@pytest.fixture
async def rated_members(
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    events: list[str],
) -> None:
    """Two members with rated handles, and reading their ratings as an event."""
    await link(user_db, make_user, MEMBER_ID, 'alice', rating=1500)
    await link(user_db, make_user, OTHER_MEMBER_ID, 'bob', rating=2100)
    read = recorded(events, 'read ratings', user_db.handles.get_cf_users_for_guild)
    monkeypatch.setattr(user_db.handles, 'get_cf_users_for_guild', read)


@pytest.fixture
def codeforces_users(bot: GraphsBot, events: list[str]) -> AsyncMock:
    """Three Codeforces users in the cache, and finding them as an event."""
    ratings = {'tourist': 3800, 'alice': 1500, 'bob': 2100}
    cache = bot.cf_cache.rating_changes_cache

    async def find(time_cutoff: int, contest_cutoff: int) -> list[str]:
        events.append('find users')
        return list(ratings)

    cache.get_users_with_more_than_n_contests = AsyncMock(side_effect=find)
    cache.get_current_rating.side_effect = ratings.get
    return cache.get_users_with_more_than_n_contests


def plot_sent(send: AsyncMock) -> tuple[discord.Embed, dict[str, Any]]:
    """The one plot sent, and what else it was sent with."""
    send.assert_awaited_once()
    assert send.await_args is not None
    options = dict(send.await_args.kwargs)
    embed = options.pop('embed')
    file = options.pop('file')
    assert isinstance(file, discord.File) and file.filename == 'plot.png'
    assert embed.image.url == 'attachment://plot.png'
    return embed, options


# How often the plots can be used


def prefix_context(
    bot: GraphsBot, author_id: int, typed: str = ''
) -> commands.Context[Any]:
    """A context of a prefix command used by ``author_id`` at NOW, with the
    arguments ``typed``.
    """
    author = make_member(author_id)
    message = MagicMock(spec=discord.Message, author=author, edited_at=None)
    message.created_at = NOW
    return commands.Context(
        message=message, bot=bot, view=StringView(typed), prefix=';'
    )


async def prepare(
    command: commands.Command[Any, ..., Any], author_id: int, typed: str = ''
) -> None:
    """Prepare ``command`` for ``author_id`` as discord.py does before running
    it: checks, arguments, then cooldown. Arguments that need more than these
    contexts give, such as a member, are left out.
    """
    with contextlib.suppress(commands.UserInputError):
        await command.prepare(prefix_context(command.cog.bot, author_id, typed))


# What each plot that needs arguments is given.
ARGUMENTS = {'visualrank': '1950'}


@pytest.mark.parametrize('name', PLOTS)
async def test_each_plot_can_be_used_once_every_20_seconds_by_each_member(
    bot: GraphsBot, name: str
) -> None:
    command = bot.get_command(f'plot {name}')
    assert command is not None
    typed = ARGUMENTS.get(name, '')

    await prepare(command, MEMBER_ID, typed)
    with pytest.raises(commands.CommandOnCooldown) as raised:
        await prepare(command, MEMBER_ID, typed)
    # Another member's use isn't held back.
    await prepare(command, OTHER_MEMBER_ID, typed)

    assert raised.value.retry_after == pytest.approx(PLOT_COOLDOWN_SECONDS)
    assert raised.value.type is commands.BucketType.user
    # As /help says it.
    assert describe_cooldown(command) == 'Once every 20 seconds for each member'


async def test_a_mistyped_plot_spends_no_cooldown(bot: GraphsBot) -> None:
    command = bot.get_command('plot visualrank')
    assert command is not None
    # A member of its own: every copy of a plot shares its cooldown, which the
    # test above spends for MEMBER_ID and OTHER_MEMBER_ID.
    member_id = TYPO_MEMBER_ID

    with pytest.raises(commands.BadArgument):
        await command.prepare(prefix_context(bot, member_id, 'soon'))
    await prepare(command, member_id, '1950')
    with pytest.raises(commands.CommandOnCooldown):
        await prepare(command, member_id, '1950')


async def test_the_cooldown_test_covers_every_plot(bot: GraphsBot) -> None:
    plot = bot.get_command('plot')
    assert isinstance(plot, commands.Group)

    assert sorted(command.name for command in plot.commands) == sorted(PLOTS)


async def test_the_plot_group_s_own_command_shows_its_help_without_a_cooldown(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, events: list[str]
) -> None:
    plot = bot.get_command('plot')
    assert plot is not None
    ctx = make_context(bot, guild, 'plot', events, slash=True)
    ctx.send_help = AsyncMock()  # type: ignore[method-assign]

    await Graphs.plot.callback(cog, ctx)
    for _ in range(3):
        await prepare(plot, MEMBER_ID)

    ctx.send_help.assert_awaited_once()
    assert ctx.send_help.await_args is not None
    (shown,) = ctx.send_help.await_args.args
    assert getattr(shown, 'qualified_name', shown) == 'plot'
    assert plot.cooldown is None


# The rating distributions answer slash commands in time


@pytest.mark.usefixtures('rated_members')
@pytest.mark.parametrize('private', [True, False])
async def test_the_server_s_distribution_defers_a_slash_answer_before_reading(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    private: bool,
) -> None:
    ctx = make_context(bot, guild, 'plot distrib', events, slash=True, private=private)

    await Graphs.distrib.callback(cog, ctx)

    # Deferred first, as only the deferral must come within 3 seconds; it is
    # private when the answer is.
    assert events == ['deferred', 'read ratings']
    response(ctx).defer.assert_awaited_once_with(ephemeral=private)
    response(ctx).send_message.assert_not_awaited()
    embed, options = plot_sent(followups(ctx))
    assert embed.title == SERVER_TITLE
    assert options['ephemeral'] is private
    posted.assert_not_awaited()


@pytest.mark.usefixtures('rated_members')
async def test_the_server_s_distribution_shows_typing_on_prefix_before_reading(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
) -> None:
    ctx = make_context(bot, guild, 'plot distrib', events, slash=False)

    await Graphs.distrib.callback(cog, ctx)

    assert events == ['typing', 'read ratings']
    embed, options = plot_sent(posted)
    assert embed.title == SERVER_TITLE
    assert options['reference'] is ctx.message


@pytest.mark.parametrize('private', [True, False])
async def test_the_codeforces_distribution_defers_a_slash_answer_before_finding_users(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    codeforces_users: AsyncMock,
    private: bool,
) -> None:
    ctx = make_context(
        bot, guild, 'plot cfdistrib', events, slash=True, private=private
    )

    await Graphs.cfdistrib.callback(cog, ctx, 'normal', 'all', 10)

    assert events == ['deferred', 'find users']
    response(ctx).defer.assert_awaited_once_with(ephemeral=private)
    # Users with at least 10 rated contests, however long ago.
    codeforces_users.assert_awaited_once_with(0, 10)
    embed, options = plot_sent(followups(ctx))
    assert embed.title == 'Rating distribution of all Codeforces users (normal scale)'
    assert options['ephemeral'] is private


async def test_the_codeforces_distribution_shows_typing_on_prefix_before_finding_users(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    codeforces_users: AsyncMock,
    posted: AsyncMock,
) -> None:
    ctx = make_context(bot, guild, 'plot cfdistrib', events, slash=False)

    await Graphs.cfdistrib.callback(cog, ctx)

    assert events == ['typing', 'find users']
    embed, _ = plot_sent(posted)
    assert embed.title == 'Rating distribution of active Codeforces users (log scale)'


@pytest.mark.parametrize(
    ('mode', 'activity', 'error'),
    [
        ('linear', 'active', 'Mode should be either `log` or `normal`'),
        ('log', 'recent', 'Activity should be either `active` or `all`'),
    ],
)
async def test_a_wrong_choice_is_refused_before_the_answer_is_deferred(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    codeforces_users: AsyncMock,
    mode: str,
    activity: str,
    error: str,
) -> None:
    # So the refusal is the slash command's first answer, which the error
    # handler can still make private.
    ctx = make_context(bot, guild, 'plot cfdistrib', events, slash=True)

    with pytest.raises(GraphCogError, match=error):
        await Graphs.cfdistrib.callback(cog, ctx, mode, activity, 5)

    assert events == []
    response(ctx).defer.assert_not_awaited()
    codeforces_users.assert_not_awaited()


# Plots of a server with nothing to plot


async def test_the_server_s_distribution_says_so_when_nobody_linked_a_handle(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, events: list[str]
) -> None:
    ctx = make_context(bot, guild, 'plot distrib', events, slash=True)

    with pytest.raises(GraphCogError) as raised:
        await Graphs.distrib.callback(cog, ctx)

    assert str(raised.value) == NO_RATED_MEMBERS_MESSAGE
    assert NO_RATED_MEMBERS_MESSAGE == (
        'No member of this server has linked a rated Codeforces handle yet.'
    )
    followups(ctx).assert_not_awaited()


async def test_the_server_s_distribution_counts_only_rated_members_still_here(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
) -> None:
    # An unrated handle, and a rated one of a member who has left.
    await link(user_db, make_user, MEMBER_ID, 'alice', rating=None)
    await link(user_db, make_user, LEFT_MEMBER_ID, 'carol', rating=1900)
    ctx = make_context(bot, guild, 'plot distrib', events, slash=True)

    with pytest.raises(GraphCogError, match=NO_RATED_MEMBERS_MESSAGE):
        await Graphs.distrib.callback(cog, ctx)


async def test_the_plot_by_country_says_so_when_no_handle_has_a_country(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
) -> None:
    await link(user_db, make_user, MEMBER_ID, 'alice', country=None)
    ctx = make_context(bot, guild, 'plot country', events, slash=False)

    with pytest.raises(GraphCogError) as raised:
        await Graphs.country.callback(cog, ctx)

    assert str(raised.value) == NO_COUNTRIES_MESSAGE
    assert NO_COUNTRIES_MESSAGE == (
        'No member of this server has linked a Codeforces handle with a country yet.'
    )
    posted.assert_not_awaited()


async def test_the_plot_by_country_counts_the_members_of_each_country(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
) -> None:
    await link(user_db, make_user, MEMBER_ID, 'alice', country='Poland')
    await link(user_db, make_user, OTHER_MEMBER_ID, 'bob', country='Poland')
    ctx = make_context(bot, guild, 'plot country', events, slash=False)

    await Graphs.country.callback(cog, ctx)

    embed, _ = plot_sent(posted)
    assert embed.title == 'Distribution of server members by country'


async def test_the_plot_by_country_skips_an_empty_argument(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
) -> None:
    await link(user_db, make_user, MEMBER_ID, 'alice', country='Poland')
    ctx = make_context(bot, guild, 'plot country', events, slash=False)

    await Graphs.country.callback(cog, ctx, '', *[''] * 8)

    embed, _ = plot_sent(posted)
    assert embed.title == 'Distribution of server members by country'


async def test_the_plot_by_country_counts_a_country_given_twice_once(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await link(user_db, make_user, MEMBER_ID, 'alice', country='Poland')
    ctx = make_context(bot, guild, 'plot country', events, slash=False)
    drawn: list[list[str]] = []
    swarmplot = graphs.sns.swarmplot

    def record(*args: Any, **kwargs: Any) -> Any:
        drawn.append(list(kwargs['order']))
        return swarmplot(*args, **kwargs)

    monkeypatch.setattr(graphs.sns, 'swarmplot', record)

    await Graphs.country.callback(cog, ctx, *['Poland'] * 8, 'poland')

    assert drawn == [['Poland']]
    plot_sent(posted)


# The plot of extremes, from the problems the bot has

# The rated contests of the handle plotted: the bot has the problems of
# CACHED, knows the contest UNCACHED without its problems, and has no contest
# UNKNOWN in its contest list.
CACHED, OTHER_CACHED, UNCACHED, UNKNOWN = 2201, 2202, 2203, 2204
EXTREME_HANDLE = 'tourist'


def extreme_contest(contest_id: int) -> cf.Contest:
    return cf.Contest(
        id=contest_id,
        name=f'Codeforces Round {contest_id}',
        startTimeSeconds=1_700_000_000 + (contest_id - CACHED) * 7 * 24 * 60 * 60,
        durationSeconds=2 * 60 * 60,
        type='CF',
        phase='FINISHED',
        preparedBy=None,
    )


def extreme_problem(contest_id: int, index: str, rating: int) -> cf.Problem:
    return cf.Problem(
        contestId=contest_id,
        problemsetName=None,
        index=index,
        name=f'Problem {contest_id}{index}',
        type='PROGRAMMING',
        points=None,
        rating=rating,
        tags=[],
    )


# The problems the bot has: A, B and C of each contest it has.
EXTREME_PROBLEMS = {
    contest_id: [
        extreme_problem(contest_id, index, rating)
        for index, rating in (('A', 800), ('B', 1400), ('C', 2000))
    ]
    for contest_id in (CACHED, OTHER_CACHED)
}


def unrated(contest_id: int) -> list[cf.Problem]:
    """The problems of ``contest_id`` that the bot has, as they are until
    Codeforces rates them, days after the contest.
    """
    return [problem._replace(rating=None) for problem in EXTREME_PROBLEMS[contest_id]]


def contest_submission(problem: cf.Problem, verdict: str) -> cf.Submission:
    """``EXTREME_HANDLE``'s submission to ``problem`` during its contest."""
    assert problem.contestId is not None
    return cf.Submission(
        id=problem.contestId * 1000 + ord(problem.index),
        contestId=problem.contestId,
        problem=problem,
        author=cf.Party(
            contestId=problem.contestId,
            members=[cf.Member(EXTREME_HANDLE)],
            participantType='CONTESTANT',
            teamId=None,
            teamName=None,
            ghost=False,
            room=None,
            startTimeSeconds=None,
        ),
        programmingLanguage='C++',
        verdict=verdict,
        creationTimeSeconds=0,
        relativeTimeSeconds=0,
    )


def rated_in(contest_id: int, new_rating: int) -> cf.RatingChange:
    return cf.RatingChange(
        contestId=contest_id,
        contestName=f'Codeforces Round {contest_id}',
        handle=EXTREME_HANDLE,
        rank=100,
        ratingUpdateTimeSeconds=1_700_000_000 + contest_id,
        oldRating=new_rating - 10,
        newRating=new_rating,
    )


class ExtremesCodeforces:
    """What the plot of extremes reads: the handle's rating changes and
    submissions from Codeforces, and the bot's contests and problems.
    """

    def __init__(
        self,
        bot: GraphsBot,
        monkeypatch: pytest.MonkeyPatch,
        events: list[str],
        contest_ids: list[int],
        submissions: list[cf.Submission],
    ) -> None:
        changes = [
            rated_in(contest_id, 1500 + n) for n, contest_id in enumerate(contest_ids)
        ]
        self.rating = AsyncMock(return_value=changes)
        self.status = AsyncMock(
            side_effect=recorded(events, 'read submissions', self._status)
        )
        self.submissions = submissions
        monkeypatch.setattr(cf.user, 'rating', self.rating)
        monkeypatch.setattr(cf.user, 'status', self.status)

        def get_contest(contest_id: int) -> cf.Contest:
            if contest_id == UNKNOWN:
                raise ContestNotFound(contest_id)
            return extreme_contest(contest_id)

        async def get_problemsets(
            contest_ids: Iterable[int],
        ) -> dict[int, list[cf.Problem]]:
            return {
                contest_id: EXTREME_PROBLEMS[contest_id]
                for contest_id in contest_ids
                if contest_id in EXTREME_PROBLEMS
            }

        bot.cf_cache.contest_cache.get_contest.side_effect = get_contest
        bot.cf_cache.problemset_cache.get_problemsets = AsyncMock(
            side_effect=get_problemsets
        )
        # What each plot was drawn from: (contest ID, submissions) by contest.
        self.plotted: list[list[tuple[int, list[cf.Submission]]]] = []
        plot = graphs._plot_extreme

        def drawn(
            fig: Figure,
            ax: Axes,
            handle: str,
            rating: int,
            packed: list[tuple[cf.Contest, list[cf.Problem], list[cf.Submission]]],
            *args: Any,
        ) -> None:
            self.plotted.append([(contest.id, subs) for contest, _, subs in packed])
            plot(fig, ax, handle, rating, packed, *args)

        monkeypatch.setattr(graphs, '_plot_extreme', drawn)

    async def _status(self, *, handle: str) -> list[cf.Submission]:
        assert handle == EXTREME_HANDLE
        return self.submissions


SOLVED_A_AND_B = [
    contest_submission(EXTREME_PROBLEMS[CACHED][0], 'OK'),
    contest_submission(EXTREME_PROBLEMS[CACHED][1], 'OK'),
    contest_submission(EXTREME_PROBLEMS[CACHED][2], 'WRONG_ANSWER'),
]


@pytest.mark.parametrize(
    ('contest_ids', 'note'),
    [
        ([CACHED, UNCACHED, UNKNOWN], EXTREMES_LEFT_OUT_NOTE.format(count=2)),
        ([CACHED, UNCACHED], EXTREMES_LEFT_OUT_ONE_NOTE),
        ([UNKNOWN, CACHED], EXTREMES_LEFT_OUT_ONE_NOTE),
        ([CACHED], None),
    ],
    ids=['two left out', 'one without problems', 'one unknown', 'none left out'],
)
async def test_the_extremes_plot_leaves_out_contests_whose_problems_it_lacks(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    contest_ids: list[int],
    note: str | None,
) -> None:
    # A submission to a contest left out, which the plot doesn't read.
    elsewhere = contest_submission(extreme_problem(UNCACHED, 'A', 800), 'OK')
    codeforces = ExtremesCodeforces(
        bot, monkeypatch, events, contest_ids, [*SOLVED_A_AND_B, elsewhere]
    )
    ctx = make_context(bot, guild, 'plot extreme', events, slash=False)

    await Graphs.extreme.callback(cog, ctx, EXTREME_HANDLE)

    assert codeforces.plotted == [[(CACHED, SOLVED_A_AND_B)]]
    embed, _ = plot_sent(posted)
    assert embed.title == 'Codeforces extremes graph'
    assert embed.description == note


async def test_the_extremes_plot_says_so_when_the_bot_has_no_problems_to_plot(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    codeforces = ExtremesCodeforces(
        bot, monkeypatch, events, [UNCACHED, UNKNOWN], SOLVED_A_AND_B
    )
    ctx = make_context(bot, guild, 'plot extreme', events, slash=False)

    with pytest.raises(GraphCogError) as raised:
        await Graphs.extreme.callback(cog, ctx, EXTREME_HANDLE)

    assert str(raised.value) == (
        "The bot doesn't have the problems of `tourist`'s contests yet, so there "
        'is nothing to plot.'
    )
    assert str(raised.value) == NO_EXTREMES_MESSAGE.format(handle=EXTREME_HANDLE)
    # Refused before the submissions are asked for.
    codeforces.status.assert_not_awaited()
    assert codeforces.plotted == []
    posted.assert_not_awaited()


@pytest.mark.parametrize(
    'contest_ids',
    [[CACHED], [CACHED, OTHER_CACHED]],
    ids=['one contest', 'two contests'],
)
async def test_the_extremes_plot_says_so_when_codeforces_has_not_rated_the_problems(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    contest_ids: list[int],
) -> None:
    # The bot has the problems of every contest of the handle, but they ended
    # too recently to be rated: in the bot's problems and in the submissions.
    # Such as a newcomer's first contest, for days after it.
    for contest_id in contest_ids:
        monkeypatch.setitem(EXTREME_PROBLEMS, contest_id, unrated(contest_id))
    submissions = [
        contest_submission(problem, 'OK')
        for contest_id in contest_ids
        for problem in EXTREME_PROBLEMS[contest_id][:2]
    ]
    codeforces = ExtremesCodeforces(bot, monkeypatch, events, contest_ids, submissions)
    ctx = make_context(bot, guild, 'plot extreme', events, slash=False)

    with pytest.raises(GraphCogError) as raised:
        await Graphs.extreme.callback(cog, ctx, EXTREME_HANDLE)

    assert str(raised.value) == (
        "Codeforces hasn't rated the problems of `tourist`'s contests yet, so "
        'there is nothing to plot.'
    )
    assert str(raised.value) == NO_RATED_EXTREMES_MESSAGE.format(handle=EXTREME_HANDLE)
    # Refused before the submissions are asked for, rather than posting a
    # plot without a point.
    codeforces.status.assert_not_awaited()
    assert codeforces.plotted == []
    posted.assert_not_awaited()


async def test_the_extremes_plot_is_sent_when_any_contest_has_rated_problems(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OTHER_CACHED's problems aren't rated yet, so it gives no point, but
    # CACHED's are. The note counts only UNCACHED, whose problems the bot
    # doesn't have.
    monkeypatch.setitem(EXTREME_PROBLEMS, OTHER_CACHED, unrated(OTHER_CACHED))
    recent = [contest_submission(EXTREME_PROBLEMS[OTHER_CACHED][0], 'OK')]
    codeforces = ExtremesCodeforces(
        bot,
        monkeypatch,
        events,
        [CACHED, OTHER_CACHED, UNCACHED],
        [*SOLVED_A_AND_B, *recent],
    )
    ctx = make_context(bot, guild, 'plot extreme', events, slash=False)

    await Graphs.extreme.callback(cog, ctx, EXTREME_HANDLE)

    assert codeforces.plotted == [[(CACHED, SOLVED_A_AND_B), (OTHER_CACHED, recent)]]
    embed, _ = plot_sent(posted)
    assert embed.title == 'Codeforces extremes graph'
    assert embed.description == EXTREMES_LEFT_OUT_ONE_NOTE


def test_the_notes_about_contests_left_out_count_them() -> None:
    assert EXTREMES_LEFT_OUT_NOTE.format(count=3) == (
        "Leaves out 3 contests whose problems the bot doesn't have yet."
    )
    assert EXTREMES_LEFT_OUT_ONE_NOTE == (
        "Leaves out 1 contest whose problems the bot doesn't have yet."
    )


@pytest.mark.parametrize('legend', [True, False])
async def test_the_extremes_plot_of_contests_all_solved_or_none_solved(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    posted: AsyncMock,
    drawn: 'Drawn',
    monkeypatch: pytest.MonkeyPatch,
    legend: bool,
) -> None:
    # Every problem of one contest, and none of the other: no contest has
    # both a hardest solved and an easiest unsolved problem.
    submissions = [
        contest_submission(each, 'OK') for each in EXTREME_PROBLEMS[CACHED]
    ] + [contest_submission(EXTREME_PROBLEMS[OTHER_CACHED][0], 'WRONG_ANSWER')]
    codeforces = ExtremesCodeforces(
        bot, monkeypatch, events, [CACHED, OTHER_CACHED], submissions
    )
    ctx = make_context(bot, guild, 'plot extreme', events, slash=False)
    args = [EXTREME_HANDLE] if legend else [EXTREME_HANDLE, '+nolegend']

    # Plotted, without matplotlib's warning about a legend with no labels.
    with warnings.catch_warnings():
        warnings.filterwarnings('error', 'No artists with labels')
        await Graphs.extreme.callback(cog, ctx, *args)

    assert [contest_id for contest_id, _ in codeforces.plotted[0]] == [
        CACHED,
        OTHER_CACHED,
    ]
    embed, _ = plot_sent(posted)
    assert embed.description is None
    # The contest solved through is a star at its hardest problem, in the
    # solved colour; the other a cross at its easiest, in the unsolved one.
    # Each point is drawn over an outline of its own.
    solved, unsolved = to_rgba('tab:orange'), to_rgba('tab:blue')
    marked = {
        colour: ys
        for colour, ys in zip(drawn.scatter_colours, drawn.scatter_ys, strict=True)
        if colour in (solved, unsolved)
    }
    assert marked == {solved: [2000.0], unsolved: [800.0]}


# The help of the plot group


async def test_the_plot_group_s_help_explains_how_to_name_handles_and_filters(
    bot: GraphsBot,
) -> None:
    plot = bot.get_command('plot')
    assert plot is not None

    description, examples = split_help(plot.help)

    # Members by name, with quotes around a name with spaces, or by mention.
    assert '`!Alice`' in description
    assert '`"!Alice Smith"`' in description
    assert 'put `!` before\na mention' in plot.help.replace('        ', '')
    # /help shows each filter on a line of its own.
    lines = description.splitlines()
    for token in (
        '`+contest`',
        '`+team`',
        '`+dp`',
        '`~math`',
        '`r>=1500`',
        '`d>=2024`',
        '`d<01062025`',
        '`c+div2`',
        '`i+A`',
    ):
        assert [line for line in lines if line.startswith('- ') and token in line]
    assert 'yyyy, mmyyyy or ddmmyyyy' in description
    assert '/plot distrib' in examples
    assert ';plot rating tourist !Alice' in examples


async def test_the_options_of_the_codeforces_distribution_say_their_defaults(
    bot: GraphsBot,
) -> None:
    command = bot.get_command('plot cfdistrib')
    assert isinstance(command, commands.HybridCommand)
    app = command.app_command
    assert app is not None

    # The slash command's options are as they were: only their descriptions
    # are new.
    assert [
        (option.name, option.type, option.required) for option in app.parameters
    ] == [
        ('mode', discord.AppCommandOptionType.string, False),
        ('activity', discord.AppCommandOptionType.string, False),
        ('contest_cutoff', discord.AppCommandOptionType.integer, False),
    ]
    descriptions = {option.name: option.description for option in app.parameters}
    assert descriptions['mode'].endswith('log or normal; log if left out')
    assert descriptions['activity'].endswith('active if left out')
    assert descriptions['contest_cutoff'].endswith('5 if left out')
    # discord.py works the prefix usage out for itself.
    assert command.usage is None
    assert command.signature == '[mode=log] [activity=active] [contest_cutoff=5]'


# Handles, whatever their case


def rating_change(handle: str, rank: int, old: int, new: int) -> cf.RatingChange:
    return cf.RatingChange(
        contestId=1950,
        contestName='Codeforces Round',
        handle=handle,
        rank=rank,
        ratingUpdateTimeSeconds=1_700_000_000,
        oldRating=old,
        newRating=new,
    )


async def test_visualrank_matches_handles_whatever_their_case(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    user_db: UserDbConn,
    events: list[str],
    posted: AsyncMock,
    drawn: 'Drawn',
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # alice is linked here, and carol named, each in a case of their own.
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'alice')
    changes = [
        rating_change('ALICE', 1, 1500, 1550),
        rating_change('Carol', 2, 1400, 1380),
        rating_change('stranger', 3, 1500, 1400),
    ]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=changes))
    monkeypatch.setattr(
        graphs.cf_common, 'resolve_handles', AsyncMock(return_value=['carol'])
    )
    ctx = make_context(bot, guild, 'plot visualrank', events, slash=False)

    await Graphs.visualrank.callback(cog, ctx, 1950, 'carol', '+server')

    assert drawn.scatter_xs == [[1, 2]]
    assert drawn.annotations == ['Carol']
    assert drawn.figsize == (12.0, 8.0)
    # Every rank, and at least 200 either way, with a margin of 50.
    assert drawn.xlim == (-50, 52)
    assert drawn.ylim == (-250, 250)


async def test_visualrank_with_no_change_in_its_view_says_so(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    user_db: UserDbConn,
    events: list[str],
    posted: AsyncMock,
    drawn: 'Drawn',
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The server's members all moved by more than 250, as newcomers do in
    # their first contest, and no handle was named to widen the view.
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'newcomer')
    await user_db.handles.set_handle(OTHER_MEMBER_ID, GUILD_ID, 'faller')
    changes = [
        rating_change('newcomer', 1, 0, 500),
        rating_change('faller', 2, 1500, 1200),
        rating_change('stranger', 3, 1500, 1510),
    ]
    monkeypatch.setattr(cf.contest, 'ratingChanges', AsyncMock(return_value=changes))
    monkeypatch.setattr(graphs.cf_common, 'resolve_handles', AsyncMock(return_value=[]))
    ctx = make_context(bot, guild, 'plot visualrank', events, slash=False)

    with pytest.raises(GraphCogError) as raised:
        await Graphs.visualrank.callback(cog, ctx, 1950, '+server')

    assert str(raised.value) == (
        'No rating change in `Codeforces Round` is within -250 to +250, the '
        "plot's view. Name a handle to widen the view to its change."
    )
    assert str(raised.value) == NO_VISUALRANK_POINTS_MESSAGE.format(
        contest='`Codeforces Round`', low=-250, high=250
    )
    assert drawn.saved == 0
    posted.assert_not_awaited()


# The heaviest plots run one at a time in a server

HEAVY_PLOTS = ['cfdistrib', 'centile', 'country', 'visualrank']
OTHER_GUILD_ID = 1_100_000_000_000_000_002
# Members of their own: the plots' cooldowns are shared by every copy.
FIRST_ID, SECOND_ID, ELSEWHERE_ID = (1_400_000_000_000_000_010 + n for n in range(3))


def server_context(
    bot: GraphsBot, author_id: int, guild_id: int, typed: str
) -> commands.Context[Any]:
    """``prefix_context``, in the server ``guild_id``."""
    ctx = prefix_context(bot, author_id, typed)
    ctx.message.guild = MagicMock(spec=discord.Guild, id=guild_id)
    return ctx


@pytest.mark.parametrize('name', PLOTS)
async def test_the_heaviest_plots_run_one_at_a_time_in_each_server(
    bot: GraphsBot, name: str
) -> None:
    # Each reads every cached rating, a contest's rating changes or every
    # member's handle, and draws a large plot.
    command = bot.get_command(f'plot {name}')
    assert command is not None
    typed = ARGUMENTS.get(name, '')
    running = server_context(bot, FIRST_ID, GUILD_ID, typed)
    second = server_context(bot, SECOND_ID, GUILD_ID, typed)
    elsewhere = server_context(bot, ELSEWHERE_ID, OTHER_GUILD_ID, typed)
    # Prepared, as discord.py does before running it: it holds its place.
    with contextlib.suppress(commands.UserInputError):
        await command.prepare(running)
    try:
        if name in HEAVY_PLOTS:
            with pytest.raises(commands.MaxConcurrencyReached) as refused:
                await command.prepare(second)
            assert refused.value.per is commands.BucketType.guild
            # A slash command gives its place back even when refused: that
            # must not let the next one run alongside.
            assert command._max_concurrency is not None
            await command._max_concurrency.release(second.message)
            with pytest.raises(commands.MaxConcurrencyReached):
                await command.prepare(second)
        else:
            with contextlib.suppress(commands.UserInputError):
                await command.prepare(second)
        # Another server isn't held back.
        with contextlib.suppress(commands.UserInputError):
            await command.prepare(elsewhere)
    finally:
        # Given back, as discord.py does once each ends.
        if command._max_concurrency is not None:
            for ctx in (running, elsewhere):
                await command._max_concurrency.release(ctx.message)


# Numbers the plots take in their arguments.


@pytest.mark.parametrize(
    ('arg', 'number'),
    [('s=1', 1), ('s=100', 100), ('s=٣', 3), ('b=050', 50)],
)
def test_a_whole_number_in_range_is_taken(arg: str, number: int) -> None:
    assert graphs._whole_number(arg, arg[:2], 1, 100) == number


@pytest.mark.parametrize('arg', ['s=0', 's=101', 's=', 's=x', 's=²', 's=-1', 's=1.0'])
def test_any_other_number_is_refused_as_an_argument(arg: str) -> None:
    with pytest.raises(cf_common.ParamParseError) as refused:
        graphs._whole_number(arg, 's=', 1, 100)

    assert str(refused.value) == f'`{arg}`: give a whole number from 1 to 100.'


def test_the_bounds_are_those_the_help_gives() -> None:
    assert (
        graphs.MAX_PHASE_DAYS,
        graphs.MAX_BIN_SIZE,
        graphs.MAX_POINT_SIZE,
        graphs.MAX_CONTEST_CUTOFF,
    ) == (10000, 1000, 100, 1000)


# Every plot, drawn from small data
#
# alice is linked to MEMBER_ID. Her solves: two in contest ROUND_ONE, one
# virtually in ROUND_THREE and one in practice; bob has one in practice. What
# each plot draws is read from its figure as it is saved.

ROUND_ONE, ROUND_TWO, ROUND_THREE = 1001, 1002, 1003
# When the solves were made: days apart in 2025.
SOLVED_FROM = 1_740_000_000
DAY = 24 * 60 * 60


def round_contest(contest_id: int) -> cf.Contest:
    return cf.Contest(
        id=contest_id,
        name=f'Codeforces Round {contest_id}',
        startTimeSeconds=1_700_000_000 + (contest_id - ROUND_ONE) * 7 * DAY,
        durationSeconds=2 * 60 * 60,
        type='CF',
        phase='FINISHED',
        preparedBy=None,
    )


def problem(contest_id: int, index: str, rating: int) -> cf.Problem:
    return cf.Problem(
        contestId=contest_id,
        problemsetName=None,
        index=index,
        name=f'Problem {contest_id}{index}',
        type='PROGRAMMING',
        points=None,
        rating=rating,
        tags=['math'],
    )


def solve(
    handle: str,
    solved: cf.Problem,
    participant_type: str,
    day: int,
    minute: int,
    verdict: str = 'OK',
) -> cf.Submission:
    """``handle``'s submission to ``solved`` on day ``day``, ``minute``
    minutes into the contest.
    """
    assert solved.contestId is not None
    return cf.Submission(
        id=solved.contestId * 1000 + ord(solved.index[0]) + day,
        contestId=solved.contestId,
        problem=solved,
        author=cf.Party(
            contestId=solved.contestId,
            members=[cf.Member(handle)],
            participantType=participant_type,
            teamId=None,
            teamName=None,
            ghost=False,
            room=None,
            startTimeSeconds=None,
        ),
        programmingLanguage='C++',
        verdict=verdict,
        creationTimeSeconds=SOLVED_FROM + day * DAY,
        relativeTimeSeconds=minute * 60,
    )


def submissions_of(handle: str) -> list[cf.Submission]:
    """``handle``'s submissions, new each time: the filter sorts them."""
    if handle == 'alice':
        return [
            solve('alice', problem(ROUND_ONE, 'A', 800), 'CONTESTANT', 0, 10),
            solve('alice', problem(ROUND_ONE, 'B', 1400), 'CONTESTANT', 0, 30),
            solve(
                'alice',
                problem(ROUND_ONE, 'C', 2000),
                'CONTESTANT',
                0,
                90,
                'WRONG_ANSWER',
            ),
            solve('alice', problem(ROUND_THREE, 'A', 1000), 'VIRTUAL', 5, 15),
            solve('alice', problem(ROUND_TWO, 'A', 1200), 'PRACTICE', 9, 100_000),
        ]
    if handle == 'bob':
        return [solve('bob', problem(ROUND_TWO, 'C', 1600), 'PRACTICE', 3, 100_000)]
    if handle == 'dave':
        # A first problem of each round, solved after 10, 20 and 60 minutes.
        return [
            solve('dave', problem(contest_id, 'A', 800), 'CONTESTANT', day, minute)
            for day, (contest_id, minute) in enumerate(
                [(ROUND_ONE, 10), (ROUND_TWO, 20), (ROUND_THREE, 60)]
            )
        ]
    return []


def rating_history(handle: str, *ratings: int) -> list[cf.RatingChange]:
    """``handle``'s rating changes, from unrated through ``ratings``."""
    olds = (0, *ratings[:-1])
    return [
        cf.RatingChange(
            contestId=ROUND_ONE + n,
            contestName=f'Codeforces Round {ROUND_ONE + n}',
            handle=handle,
            rank=10,
            ratingUpdateTimeSeconds=SOLVED_FROM + n * 7 * DAY,
            oldRating=old,
            newRating=new,
        )
        for n, (old, new) in enumerate(zip(olds, ratings, strict=True))
    ]


# Each handle's rating changes, a week apart from SOLVED_FROM: alice's last
# contest, from 5 March 2025 on, took her down from her peak, and frank's up
# to his; carol has had one contest; grace's last rose, but not back to her
# peak; henry stayed at his peak once, and later climbed back to it.
RATING_CHANGES = {
    'alice': rating_history('alice', 1400, 1650, 1600),
    'bob': [],
    'carol': rating_history('carol', 467),
    'frank': rating_history('frank', 1300, 1500, 1700),
    'grace': rating_history('grace', 1400, 1650, 1500, 1600),
    'henry': rating_history('henry', 1400, 1650, 1650, 1600, 1650),
}
LAST_CONTESTS = 'd>=01032025'
# The current rating of every Codeforces user the bot knows, and of the
# handles marked.
ALL_RATINGS = [1200, 1500, 1500, 1800, 2400]
CURRENT_RATINGS = {'alice': 1600, 'bob': 2100, 'carol': None}


class Drawn:
    """What the plot saved last was drawn with."""

    def __init__(self) -> None:
        self.saved = 0
        self.legend: list[str] | None = None
        self.legend_title = ''
        self.annotations: list[str] = []
        self.lines: list[tuple[list[Any], list[Any]]] = []
        self.scattered = 0
        # What each legend entry stands for, and the colours of the lines and
        # of the points scattered.
        self.legend_kinds: list[str] = []
        self.legend_colours: list[tuple[float, ...]] = []
        self.line_colours: list[tuple[float, ...]] = []
        self.scatter_colours: list[tuple[float, ...]] = []
        # The x and y values of each point set scattered, y smallest first.
        self.scatter_xs: list[list[float]] = []
        self.scatter_ys: list[list[float]] = []
        self.figsize: tuple[float, float] | None = None
        # Whether the x axis has ticks, and how far each label is turned.
        self.x_ticks_shown = False
        self.x_label_rotations: list[float] = []
        self.x_label_alignments: list[str] = []
        # The thread each plot was drawn in.
        self.threads: list[str] = []
        # The view's limits, and how many bars (and other patches) it has.
        self.xlim: tuple[float, float] = (0, 0)
        self.ylim: tuple[float, float] = (0, 0)
        self.bars = 0


def colour(artist: Any) -> tuple[float, ...]:
    """The colour a line, a bar or a set of points is drawn in."""
    if isinstance(artist, Line2D):
        return to_rgba(artist.get_color())
    face = artist.get_facecolor()
    # A set of points has a colour for each; a bar has one.
    return tuple(map(float, face[0] if isinstance(face[0], Iterable) else face))


@pytest.fixture
def drawn(monkeypatch: pytest.MonkeyPatch) -> Iterator[Drawn]:
    """Records each figure as the plot saves it, then saves it as the plot
    would. Each must be drawn in the one plot thread, as every plot is, one at
    a time.
    """
    record = Drawn()
    render = gc.render

    def recorded(fig: Figure, ax: Axes) -> None:
        legend = ax.get_legend()
        record.saved += 1
        record.threads.append(threading.current_thread().name)
        record.figsize = tuple(fig.get_size_inches())
        ticks = ax.xaxis.get_major_ticks()
        record.x_ticks_shown = bool(ticks) and ticks[0].tick1line.get_visible()
        record.x_label_rotations = [
            label.get_rotation() for label in ax.get_xticklabels()
        ]
        record.x_label_alignments = [
            label.get_horizontalalignment() for label in ax.get_xticklabels()
        ]
        record.legend = (
            None if legend is None else [text.get_text() for text in legend.get_texts()]
        )
        record.legend_title = '' if legend is None else legend.get_title().get_text()
        record.annotations = [text.get_text() for text in ax.texts]
        record.lines = [
            (list(line.get_xdata()), list(line.get_ydata())) for line in ax.lines
        ]
        record.scattered = len(ax.collections)
        record.legend_kinds = (
            [] if legend is None else [type(h).__name__ for h in legend.legend_handles]
        )
        record.legend_colours = (
            [] if legend is None else [colour(h) for h in legend.legend_handles]
        )
        record.line_colours = [to_rgba(line.get_color()) for line in ax.lines]
        record.scatter_colours = [
            tuple(points.get_facecolor()[0]) for points in ax.collections
        ]
        record.scatter_xs = [
            [float(x) for x, _ in points.get_offsets()] for points in ax.collections
        ]
        record.scatter_ys = [
            sorted(float(y) for _, y in points.get_offsets())
            for points in ax.collections
        ]
        record.xlim = tuple(map(float, ax.get_xlim()))
        record.ylim = tuple(map(float, ax.get_ylim()))
        record.bars = len(ax.patches)

    def rendered(
        draw: gc.Draw, figsize: tuple[float, float] | None = None
    ) -> discord.File:
        def drawn_and_recorded(fig: Figure, ax: Axes) -> None:
            draw(fig, ax)
            recorded(fig, ax)

        return render(drawn_and_recorded, figsize)

    monkeypatch.setattr(gc, 'render', rendered)
    yield record
    assert [name for name in record.threads if not name.startswith('plot')] == []


@pytest.fixture
async def codeforces(
    bot: GraphsBot,
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
) -> MagicMock:
    """Codeforces, as small data: alice is linked to MEMBER_ID, and the bot
    knows the three rounds.
    """
    await user_db.handles.set_handle(MEMBER_ID, GUILD_ID, 'alice')
    monkeypatch.setattr(cf_common, 'user_db', user_db)
    contests = {
        contest_id: round_contest(contest_id)
        for contest_id in (ROUND_ONE, ROUND_TWO, ROUND_THREE)
    }
    bot.cf_cache.contest_cache.contest_by_id = contests
    bot.cf_cache.contest_cache.get_contest.side_effect = contests.__getitem__
    monkeypatch.setattr(cf_common, 'cf_cache', bot.cf_cache)

    async def rating(*, handle: str) -> list[cf.RatingChange]:
        return list(RATING_CHANGES[handle])

    async def status(*, handle: str) -> list[cf.Submission]:
        return submissions_of(handle)

    async def info(*, handles: list[str]) -> list[cf.User]:
        return [
            cf.User(
                handle=handle,
                firstName=None,
                lastName=None,
                country=None,
                city=None,
                organization=None,
                contribution=0,
                rating=CURRENT_RATINGS[handle],
                maxRating=None,
                lastOnlineTimeSeconds=0,
                registrationTimeSeconds=0,
                friendOfCount=0,
                titlePhoto='',
            )
            for handle in handles
        ]

    user = MagicMock()
    user.rating = AsyncMock(side_effect=rating)
    user.status = AsyncMock(side_effect=status)
    user.info = AsyncMock(side_effect=info)
    for name in ('rating', 'status', 'info'):
        monkeypatch.setattr(cf.user, name, getattr(user, name))
    bot.cf_cache.rating_changes_cache.get_all_ratings.return_value = list(ALL_RATINGS)
    return user


async def run_plot(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, name: str, *args: Any
) -> None:
    """Run ``;plot name`` with ``args``, used by MEMBER_ID."""
    ctx = make_context(bot, guild, f'plot {name}', [], slash=False)
    await getattr(Graphs, name).callback(cog, ctx, *args)


with_codeforces = pytest.mark.usefixtures('codeforces')


@with_codeforces
@pytest.mark.parametrize(
    ('args', 'legend', 'xs'),
    [
        ((), ['alice (1600)'], None),
        (('alice', 'bob'), ['alice (1600)', 'bob (Unrated)'], None),
        (('+peak',), ['alice (1650)'], None),
        (('carol', '+peak'), ['carol (467)'], None),
        (('+number',), ['alice (1600)'], [[1, 2, 3]]),
        (('d>=2025', 'd<2026'), ['alice (1600)'], None),
    ],
    ids=['yours', 'two handles', 'peaks', 'first contest', 'numbered', 'dated'],
)
async def test_the_rating_plot_labels_each_handle_with_its_rating(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    args: tuple[str, ...],
    legend: list[str],
    xs: list[list[int]] | None,
) -> None:
    await run_plot(bot, cog, guild, 'rating', *args)

    embed, _ = plot_sent(posted)
    assert embed.title == 'Rating graph on Codeforces'
    assert drawn.legend == legend
    if xs is not None:
        # The handles' lines come first, then the rank bands' grid lines.
        assert [x for x, _ in drawn.lines[:1]] == xs


@with_codeforces
@pytest.mark.parametrize(
    'handles', [('alice', 'frank'), ('frank', 'alice')], ids=['last', 'first']
)
async def test_the_rating_plot_with_peaks_plots_any_handle_that_has_one(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    handles: tuple[str, str],
) -> None:
    # alice's last contest set no peak, but frank's did.
    await run_plot(
        bot, cog, guild, 'rating', *handles, '+peak', '+number', LAST_CONTESTS
    )

    plot_sent(posted)
    frank = handles.index('frank')
    assert drawn.legend is not None and drawn.legend[frank] == 'frank (1700)'
    peaks = {'alice': [], 'frank': [1700]}
    assert [ys for _, ys in drawn.lines[:2]] == [peaks[handle] for handle in handles]


@with_codeforces
async def test_the_rating_plot_with_peaks_plots_only_new_highest_ratings(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'rating', '+peak', '+number')

    # Her first contest gave her first rating, so her first peak, though below
    # 1500; her last took her down.
    assert [ys for _, ys in drawn.lines[:1]] == [[1400, 1650]]


@with_codeforces
async def test_the_rating_plot_with_peaks_skips_a_rise_short_of_the_peak(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'rating', 'grace', '+peak', '+number')

    # 1500 to 1600 was a rise, but not back up to 1650.
    assert drawn.legend == ['grace (1650)']
    assert [ys for _, ys in drawn.lines[:1]] == [[1400, 1650]]


@with_codeforces
async def test_the_rating_plot_with_peaks_keeps_a_peak_held_or_reached_again(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'rating', 'henry', '+peak', '+number')

    # Staying at 1650, and climbing back to exactly 1650, both count.
    assert [ys for _, ys in drawn.lines[:1]] == [[1400, 1650, 1650, 1650]]


@with_codeforces
@pytest.mark.parametrize(
    ('args', 'message'),
    [
        (('bob',), 'User `bob` is not rated'),
        (('bob', 'bob2'), 'None of the given users `bob`, `bob2` are rated'),
        (('d>=2030',), 'User `alice` is not rated'),
        (('+peak', LAST_CONTESTS), NO_PEAKS_MESSAGE),
    ],
    ids=['unrated', 'none rated', 'none in dates', 'no peak'],
)
async def test_the_rating_plot_says_so_when_there_is_nothing_to_plot(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    message: str,
) -> None:
    monkeypatch.setitem(RATING_CHANGES, 'bob2', [])

    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'rating', *args)

    assert str(raised.value) == message
    assert drawn.saved == 0
    posted.assert_not_awaited()


def test_the_message_of_no_peaks() -> None:
    assert NO_PEAKS_MESSAGE == 'None of the contests plotted set a new highest rating.'


@with_codeforces
@pytest.mark.parametrize(
    ('name', 'title'),
    [
        ('solved', 'Histogram of problems solved on Codeforces'),
        ('hist', 'Histogram of number of solved problems over time'),
    ],
)
async def test_a_histogram_of_one_handle_splits_the_bars_by_how_they_were_solved(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    name: str,
    title: str,
) -> None:
    await run_plot(bot, cog, guild, name)

    embed, _ = plot_sent(posted)
    assert embed.title == title
    # The wrong answer isn't a solve.
    assert drawn.legend == ['Contest: 2', 'Unofficial: 0', 'Virtual: 1', 'Practice: 1']
    assert drawn.legend_title == 'alice: 4'


@with_codeforces
@pytest.mark.parametrize('name', ['solved', 'hist'])
async def test_a_histogram_of_one_handle_counts_only_the_types_asked_for(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    name: str,
) -> None:
    await run_plot(bot, cog, guild, name, '+practice', '+contest')

    assert drawn.legend == ['Practice: 1', 'Contest: 2']
    assert drawn.legend_title == 'alice: 3'


@with_codeforces
@pytest.mark.parametrize('name', ['solved', 'hist', 'curve'])
async def test_a_plot_of_two_handles_labels_each_with_its_count(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    name: str,
) -> None:
    await run_plot(bot, cog, guild, name, 'alice', 'bob')

    plot_sent(posted)
    assert drawn.legend == ['alice: 4', 'bob: 1']
    assert drawn.legend_title == ''


@with_codeforces
async def test_a_histogram_of_two_handles_shares_its_bars(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'hist', 'alice', 'bob')

    plot_sent(posted)
    # The window runs from the first solve, in 2025, to tomorrow: far more
    # than 20 days, so each handle gets 20 of the 40 bars.
    assert drawn.bars == 40


@with_codeforces
async def test_the_curve_counts_up_each_solve(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'curve')

    embed, _ = plot_sent(posted)
    assert embed.title == 'Curve of number of solved problems over time'
    assert drawn.legend == ['alice: 4']
    # One step for each solve, and then on to now.
    assert [ys for _, ys in drawn.lines] == [[1, 2, 3, 4, 4]]


@with_codeforces
@pytest.mark.parametrize('name', ['solved', 'hist', 'curve', 'speed'])
@pytest.mark.parametrize(
    'args',
    [('r>=3000',), ('d>=2030',), ('carol',), ('alice', '+dp')],
    ids=['too hard', 'too late', 'no submissions', 'no such tag'],
)
async def test_a_plot_of_solves_says_so_when_none_is_within_the_filters(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    name: str,
    args: tuple[str, ...],
) -> None:
    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, name, *args)

    assert str(raised.value) == NO_PROBLEMS_MESSAGE
    assert NO_PROBLEMS_MESSAGE == (
        'There are no problems within the specified parameters.'
    )
    assert drawn.saved == 0
    posted.assert_not_awaited()


@with_codeforces
async def test_the_scatter_plot_labels_how_the_problems_were_solved(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'scatter')

    embed, _ = plot_sent(posted)
    assert embed.title == 'Rating vs solved problem rating for alice'
    assert drawn.legend == ['Practice', 'Regular', 'Virtual']
    # A point set for each way, and alice's rating over them; each label is
    # that of its own points.
    assert drawn.scattered == 3
    assert drawn.legend_colours == drawn.scatter_colours
    assert dict(zip(drawn.legend, drawn.scatter_ys, strict=True)) == {
        'Practice': [1200.0],
        'Regular': [800.0, 1400.0],
        'Virtual': [1000.0],
    }
    assert [ys for _, ys in drawn.lines[:1]] == [[1400, 1650, 1600]]


@with_codeforces
async def test_the_scatter_plot_without_its_legend(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    await run_plot(bot, cog, guild, 'scatter', 'alice', '+nolegend', '+contest')

    plot_sent(posted)
    assert drawn.legend is None


@with_codeforces
async def test_the_scatter_plot_of_a_handle_without_a_rating(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    # bob's one practice problem, and no rating to draw under it.
    await run_plot(bot, cog, guild, 'scatter', 'bob')

    embed, _ = plot_sent(posted)
    assert embed.title == 'Rating vs solved problem rating for bob'
    assert drawn.legend == ['Practice']
    assert drawn.scattered == 1
    assert [ys for _, ys in drawn.lines[:1]] == [[]]


@with_codeforces
@pytest.mark.parametrize(
    'args',
    [('carol',), ('alice', 'r>=3000')],
    ids=['no submissions', 'none in the filters'],
)
async def test_the_scatter_plot_says_so_when_there_is_nothing_to_plot(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    args: tuple[str, ...],
) -> None:
    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'scatter', *args)

    assert str(raised.value) == f'No submissions for user `{args[0]}`'
    assert drawn.saved == 0
    posted.assert_not_awaited()


# What the percentile plot shows: every rating the bot knows and every
# percentile, or with +zoom just around alice (1600, at 60%).
WHOLE_VIEW = ((1200, 2400), (-1.5, 101.5))
ALICE_VIEW = ((1580, 1620), (59.5, 60.5))


@with_codeforces
@pytest.mark.parametrize(
    ('args', 'marked', 'view'),
    [
        ((), ['alice'], WHOLE_VIEW),
        (('alice', 'bob'), ['alice', 'bob'], WHOLE_VIEW),
        (('alice', 'bob', '+exact'), ['alice (60.0)', 'bob (80.0)'], WHOLE_VIEW),
        (('alice', '+zoom'), ['alice'], ALICE_VIEW),
        (('+nomarker',), [], WHOLE_VIEW),
    ],
    ids=['yours', 'two handles', 'exact', 'zoomed', 'nobody'],
)
async def test_the_percentile_plot_marks_each_handle(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    codeforces: MagicMock,
    args: tuple[str, ...],
    marked: list[str],
    view: tuple[tuple[float, float], tuple[float, float]],
) -> None:
    await run_plot(bot, cog, guild, 'centile', *args)

    embed, _ = plot_sent(posted)
    assert embed.title == 'Rating/percentile relationship'
    assert drawn.annotations == marked
    # The percentile of each rating the bot knows.
    assert drawn.lines[0] == (ALL_RATINGS, [0.0, 20.0, 40.0, 60.0, 80.0])
    assert (drawn.xlim, drawn.ylim) == view
    if not marked:
        codeforces.info.assert_not_awaited()


@with_codeforces
@pytest.mark.parametrize('args', [(), ('alice',), ('+nomarker',)])
async def test_the_percentile_plot_says_so_before_the_ratings_are_loaded(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    codeforces: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    bot.cf_cache.rating_changes_cache.get_all_ratings.return_value = []
    lookup = AsyncMock(side_effect=cf_common.resolve_handles)
    monkeypatch.setattr(cf_common, 'resolve_handles', lookup)

    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'centile', *args)

    assert str(raised.value) == NO_RATINGS_MESSAGE
    assert NO_RATINGS_MESSAGE == (
        'The bot has no Codeforces ratings stored yet, so there is nothing to plot. '
        'The bot owner can load them with `;cache ratingchanges all`.'
    )
    # Refused before anyone is looked up or Codeforces asked.
    lookup.assert_not_awaited()
    codeforces.info.assert_not_awaited()
    assert drawn.saved == 0
    posted.assert_not_awaited()


@with_codeforces
async def test_the_percentile_plot_refuses_an_unrated_handle(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'centile', 'alice', 'carol')

    assert str(raised.value) == 'User `carol` is not rated'
    assert drawn.saved == 0
    posted.assert_not_awaited()


def gudgitter(member_id: int, name: str) -> MagicMock:
    member = make_member(member_id)
    member.display_name = name
    return member


@pytest.fixture
def gitgud_history(user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deltas of the gitgud problems each member solved: MEMBER_ID three,
    OTHER_MEMBER_ID none.
    """
    deltas = {MEMBER_ID: [100, -100, 300], OTHER_MEMBER_ID: []}

    async def howgud(user_id: int) -> list[int]:
        return deltas.get(user_id, [])

    monkeypatch.setattr(user_db.gitgud, 'howgud', howgud)


@pytest.mark.usefixtures('gitgud_history')
@pytest.mark.parametrize(
    ('names', 'legend'),
    [
        ((), ['Alice: 3']),
        (('Alice', 'Bob'), ['Alice: 3', 'Bob: 0']),
        (('Bob', 'Alice'), ['Bob: 0', 'Alice: 3']),
    ],
    ids=['yours', 'two members', 'the first with none'],
)
async def test_the_gitgud_plot_labels_each_member_with_their_count(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    names: tuple[str, ...],
    legend: list[str],
) -> None:
    guild.get_member(MEMBER_ID).display_name = 'Alice'
    ids = {'Alice': MEMBER_ID, 'Bob': OTHER_MEMBER_ID}
    members = [gudgitter(ids[name], name) for name in names]

    await run_plot(bot, cog, guild, 'howgud', *members)

    embed, _ = plot_sent(posted)
    assert embed.title == 'Histogram of gudgitting'
    assert drawn.legend == legend


@pytest.mark.usefixtures('gitgud_history')
@pytest.mark.parametrize(
    'names', [(), ('Bob',), ('Bob', 'Carol')], ids=['yours', 'one', 'two']
)
async def test_the_gitgud_plot_says_so_when_nobody_solved_a_gitgud_problem(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    names: tuple[str, ...],
) -> None:
    # The member using it has solved none here.
    guild.get_member(MEMBER_ID).id = LEFT_MEMBER_ID
    ids = {'Bob': OTHER_MEMBER_ID, 'Carol': TYPO_MEMBER_ID}
    members = [gudgitter(ids[name], name) for name in names]

    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'howgud', *members)

    assert str(raised.value) == NO_GITGUD_MESSAGE
    assert NO_GITGUD_MESSAGE == (
        'No gitgud problem solved yet, so there is nothing to plot.'
    )
    assert drawn.saved == 0
    posted.assert_not_awaited()


@with_codeforces
@pytest.mark.parametrize(
    ('args', 'title'),
    [
        ((), 'Plot of average time spent on a problem'),
        (('+median',), 'Plot of median time spent on a problem'),
    ],
)
async def test_the_speed_plot_times_each_contest_solve(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    args: tuple[str, ...],
    title: str,
) -> None:
    await run_plot(bot, cog, guild, 'speed', *args)

    embed, _ = plot_sent(posted)
    assert embed.title == title
    assert drawn.legend == ['alice']
    # A from the start, then B from A; the virtual A from its start. Her
    # practice problem has no time to count.
    assert drawn.lines == [([800, 1000, 1400], [10.0, 15.0, 20.0])]
    assert drawn.scattered == 0


@with_codeforces
@pytest.mark.parametrize(('args', 'minutes'), [((), 30.0), (('+median',), 20.0)])
async def test_the_speed_plot_takes_the_average_or_the_median(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    args: tuple[str, ...],
    minutes: float,
) -> None:
    # dave took 10, 20 and 60 minutes over his three 800 problems.
    await run_plot(bot, cog, guild, 'speed', 'dave', *args)

    plot_sent(posted)
    assert drawn.lines == [([800], [minutes])]


@with_codeforces
async def test_the_speed_plot_of_handles_some_without_contest_solves(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    # bob solved only in practice, and carol nothing: only alice has a line.
    await run_plot(bot, cog, guild, 'speed', 'bob', 'alice', 'carol')

    plot_sent(posted)
    assert drawn.legend == ['bob', 'alice', 'carol']
    assert [xs for xs, _ in drawn.lines] == [[], [800, 1000, 1400], []]


@with_codeforces
async def test_the_speed_plot_scatters_each_solve_of_each_handle(
    bot: GraphsBot, cog: Graphs, guild: MagicMock, posted: AsyncMock, drawn: Drawn
) -> None:
    # bob solved only in practice, so has nothing to scatter, and dave's
    # points come after alice's.
    await run_plot(bot, cog, guild, 'speed', 'alice', 'bob', 'dave', '+scatter', 's=5')

    plot_sent(posted)
    # Each handle names its own line, not the points scattered.
    assert drawn.legend == ['alice', 'bob', 'dave']
    assert drawn.legend_kinds == ['Line2D', 'Line2D', 'Line2D']
    assert drawn.legend_colours == drawn.line_colours
    assert drawn.scattered == 2
    # Each handle's points are in its line's colour.
    alice, _, dave = drawn.line_colours
    assert drawn.scatter_colours == [alice, dave]
    assert alice != dave


@with_codeforces
@pytest.mark.parametrize(
    'args', [('+practice',), ('+practice', '+scatter')], ids=['plain', 'scatter']
)
async def test_the_speed_plot_of_practice_alone_has_nothing_to_plot(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    drawn: Drawn,
    args: tuple[str, ...],
) -> None:
    with pytest.raises(GraphCogError) as raised:
        await run_plot(bot, cog, guild, 'speed', *args)

    assert str(raised.value) == NO_PROBLEMS_MESSAGE
    assert drawn.saved == 0
    posted.assert_not_awaited()


# Plots are drawn off the event loop


@with_codeforces
async def test_two_plots_at_once_each_draw_their_own_figure(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legends: list[list[str]] = []
    threads: set[str] = set()
    render = gc.render

    def rendered(
        draw: gc.Draw, figsize: tuple[float, float] | None = None
    ) -> discord.File:
        def recorded(fig: Figure, ax: Axes) -> None:
            draw(fig, ax)
            legend = ax.get_legend()
            legends.append([text.get_text() for text in legend.get_texts()])
            threads.add(threading.current_thread().name)

        return render(recorded, figsize)

    monkeypatch.setattr(gc, 'render', rendered)

    await asyncio.gather(
        run_plot(bot, cog, guild, 'rating', 'alice'),
        run_plot(bot, cog, guild, 'rating', 'frank'),
        run_plot(bot, cog, guild, 'curve', 'alice', 'bob'),
    )

    assert sorted(legends) == [
        ['alice (1600)'],
        ['alice: 4', 'bob: 1'],
        ['frank (1700)'],
    ]
    # All in the one plot thread.
    assert len(threads) == 1
    assert threads.pop().startswith('plot')
    assert posted.await_count == 3


@with_codeforces
async def test_the_event_loop_runs_while_a_plot_is_drawn(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    posted: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drawing, go_on = threading.Event(), threading.Event()
    render = gc.render

    def held(draw: gc.Draw, figsize: tuple[float, float] | None = None) -> discord.File:
        drawing.set()
        assert go_on.wait(10)
        return render(draw, figsize)

    monkeypatch.setattr(gc, 'render', held)

    plot = asyncio.ensure_future(run_plot(bot, cog, guild, 'rating'))
    try:
        await until_set(drawing, plot)
        # The loop runs other work meanwhile.
        await asyncio.wait_for(asyncio.sleep(0.05), 1)
        assert not plot.done()
    finally:  # else the plot thread stays held after a failure
        go_on.set()
    await plot

    plot_sent(posted)


@pytest.mark.parametrize(
    'module',
    [graphs, contests, rated_vc, duel, gc],
    ids=lambda module: module.__name__,
)
def test_no_plot_is_drawn_through_pyplot(module: Any) -> None:
    # pyplot's figure is one for every plot, and pyplot isn't thread-safe.
    source = inspect.getsource(module)

    assert not re.search(
        r'^\s*(from matplotlib import .*pyplot|import matplotlib\.pyplot)',
        source,
        re.MULTILINE,
    )
    assert 'plt.' not in source
    assert 'get_current_figure_as_file' not in source
    # A seaborn style changes every plot's rcParams while it lasts.
    assert 'axes_style' not in source


async def test_the_server_s_distribution_is_drawn_wide_its_ratings_turned(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
    drawn: Drawn,
) -> None:
    await link(user_db, make_user, MEMBER_ID, 'alice', rating=1500)
    await link(user_db, make_user, OTHER_MEMBER_ID, 'bob', rating=1900)
    ctx = make_context(bot, guild, 'plot distrib', events, slash=False)

    await Graphs.distrib.callback(cog, ctx)

    plot_sent(posted)
    assert drawn.figsize == (15.0, 5.0)
    assert drawn.x_label_rotations and set(drawn.x_label_rotations) == {45.0}


async def test_the_plot_by_country_is_drawn_wide_with_ticks_and_counts(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
    drawn: Drawn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # seaborn's style, which the bot sets at start-up, hides the x ticks.
    monkeypatch.setitem(matplotlib.rcParams, 'xtick.bottom', False)
    await link(user_db, make_user, MEMBER_ID, 'alice', country='Poland')
    await link(user_db, make_user, OTHER_MEMBER_ID, 'bob', country='Poland')
    ctx = make_context(bot, guild, 'plot country', events, slash=False)

    await Graphs.country.callback(cog, ctx)

    plot_sent(posted)
    assert drawn.figsize == (15.0, 5.0)
    assert drawn.annotations == ['2']
    assert drawn.x_ticks_shown
    assert drawn.x_label_rotations == [40.0]
    assert drawn.x_label_alignments == ['right']


@pytest.mark.parametrize(
    ('count', 'rotated'), [(5, False), (6, True)], ids=['five', 'six']
)
async def test_the_ratings_by_country_turn_and_tick_more_than_five_countries(
    bot: GraphsBot,
    cog: Graphs,
    guild: MagicMock,
    events: list[str],
    user_db: UserDbConn,
    make_user: Callable[..., Any],
    posted: AsyncMock,
    drawn: Drawn,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    rotated: bool,
) -> None:
    monkeypatch.setitem(matplotlib.rcParams, 'xtick.bottom', False)
    countries = ['Poland', 'Chile', 'Japan', 'Kenya', 'Peru', 'Spain'][:count]
    for number, country in enumerate(countries):
        await link(
            user_db,
            make_user,
            MEMBER_ID + number,
            f'user{number}',
            country=country,
            rating=1500 + 100 * number,
        )
    ctx = make_context(bot, guild, 'plot country', events, slash=False)

    await Graphs.country.callback(cog, ctx, *countries)

    plot_sent(posted)
    # Each member's rating is a point on the axes sent.
    assert sorted(y for ys in drawn.scatter_ys for y in ys) == [
        1500.0 + 100 * number for number in range(count)
    ]
    assert drawn.figsize == tuple(matplotlib.rcParams['figure.figsize'])
    assert drawn.legend is None
    assert drawn.x_ticks_shown is rotated
    assert set(drawn.x_label_rotations) == ({30.0} if rotated else {0.0})
    assert set(drawn.x_label_alignments) == ({'right'} if rotated else {'center'})
