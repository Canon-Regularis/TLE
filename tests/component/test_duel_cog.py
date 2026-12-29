"""Tests for the duel commands and the buttons of a challenge (tle.cogs.duel).

The cog runs on a real in-memory user database (the ``user_db`` fixture),
holding real duelists, handles and duels. Its commands are run by calling
their callbacks, as discord.py does once it has parsed the arguments. The bot
is a real one with an access service and TLE's own rule table, as TLEBot has,
so the buttons of a challenge are checked as members press them. Discord
itself (the server, its members, the interaction) is mocked.
"""

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.dbfaults import fails_cleanly_at_every_statement
from tle import constants
from tle.access.help import describe_cooldown, split_help
from tle.access.rules import Limit, Who
from tle.access.service import OFF_TEXT, AccessService
from tle.cogs import duel
from tle.cogs.duel import (
    DuelChallengeView,
    DuelCogError,
    Dueling,
    check_if_allow_self_register,
)
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    graph_common as gc,
    paginator,
)
from tle.util.cache import ContestNotFound
from tle.util.cache.problem import ProblemCache
from tle.util.db.user_db_conn import (
    Duel,
    DuelType,
    DummyUserDbConn,
    UserDbConn,
    Winner,
)
from tle.util.discord_common import NOT_ALLOWED_MESSAGE, embed_alert

# Real snowflakes are 64-bit, so use big ones.
GUILD_ID = 1_100_000_000_000_000_001
# The server where the members of another server linked their handles.
OTHER_GUILD_ID = 1_100_000_000_000_000_002
MODERATOR_ROLE_ID = 1_300_000_000_000_000_002
# Members of the server, and members of another server only, with the
# Codeforces handles they linked in this server.
ALICE, BOB, CAROL, DAVE, ERIN = (1_400_000_000_000_000_001 + n for n in range(5))
XAVIER, YVONNE, ZACK = (1_400_000_000_000_000_101 + n for n in range(3))
NAMES = {
    ALICE: 'alice',
    BOB: 'bob',
    CAROL: 'carol',
    DAVE: 'dave',
    ERIN: 'erin',
    XAVIER: 'xavier',
    YVONNE: 'yvonne',
    ZACK: 'zack',
}
IN_SERVER = (ALICE, BOB, CAROL, DAVE, ERIN)
# A line of duel ongoing: '[alice](url) vs [bob](url): [problem](url) [1500] 1m 0s'.
ONGOING_LINE = re.compile(r'^\[(\w+)\]\(\S+\) vs \[(\w+)\]\(\S+\):')


@pytest.fixture(autouse=True)
def tle_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    """TLE's roles, as the access service reads them: by name."""
    monkeypatch.setattr(constants, 'TLE_ADMIN', 'Admin')
    monkeypatch.setattr(constants, 'TLE_MODERATOR', 'Moderator')
    monkeypatch.setattr(constants, 'TLE_TRUSTED', 'Trusted')
    monkeypatch.setattr(constants, 'TLE_DEVELOPER', None)


@pytest.fixture
def problem(make_problem: Any) -> cf.Problem:
    """The problem of every duel here."""
    problem: cf.Problem = make_problem(contestId=1, index='A', name='Test Problem')
    return problem


class DuelBot(commands.Bot):
    """A bot with what the cog reads, as TLEBot has: the user database, the
    Codeforces cache and the access service.
    """

    user_db: UserDbConn
    cf_cache: Any
    access: AccessService


class FakeProblemCache(SimpleNamespace):
    """The problem cache's lookups, over the problems by name given; none by
    contest and index, unless given.
    """

    find = ProblemCache.find

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault('problem_by_key', {})
        super().__init__(**kwargs)


@pytest.fixture
async def bot(
    user_db: UserDbConn, problem: cf.Problem, make_contest: Any
) -> AsyncIterator[DuelBot]:
    """The bot, whose access service has TLE's own rule table."""
    bot = DuelBot(command_prefix=';', intents=discord.Intents.none())
    bot.user_db = user_db
    bot.cf_cache = SimpleNamespace(
        problem_cache=FakeProblemCache(problem_by_name={problem.name: problem}),
        contest_cache=SimpleNamespace(get_contest=lambda _: make_contest(id=1)),
    )
    bot.access = AccessService(bot)
    yield bot
    await bot.close()


@pytest.fixture
async def cog(bot: DuelBot) -> AsyncIterator[Dueling]:
    cog = Dueling(bot)
    yield cog
    await cog.cog_unload()  # its challenges' timers


@pytest.fixture
def guild() -> MagicMock:
    """The server, whose members are those of IN_SERVER that tests add."""
    guild = MagicMock(spec=discord.Guild, id=GUILD_ID)
    guild.members_by_id = {}
    guild.get_member.side_effect = guild.members_by_id.get
    return guild


@pytest.fixture
async def members(
    guild: MagicMock, user_db: UserDbConn, make_user: Any
) -> dict[int, MagicMock]:
    """The server's members, every one a duelist with a linked handle. The
    members of another server are duelists too, with handles linked there.
    """
    for user_id, name in NAMES.items():
        await user_db.duels.register_duelist(user_id)
        await user_db.handles.cache_cf_user(make_user(handle=name))
        if user_id in IN_SERVER:
            await user_db.handles.set_handle(user_id, GUILD_ID, name)
            guild.members_by_id[user_id] = make_member(guild, user_id)
        else:
            await user_db.handles.set_handle(user_id, OTHER_GUILD_ID, name)
    found: dict[int, MagicMock] = guild.members_by_id
    return found


def make_member(guild: MagicMock, user_id: int, *roles: str) -> MagicMock:
    member = MagicMock(spec=discord.Member, id=user_id, guild=guild)
    member.mention = f'<@{user_id}>'
    member.display_name = NAMES[user_id]
    member.guild_permissions = discord.Permissions.none()
    member.roles = []
    for name in roles:
        role = MagicMock(spec=discord.Role, id=MODERATOR_ROLE_ID)
        role.name = name  # not MagicMock(name=...), which names the mock itself
        member.roles.append(role)
    return member


def make_ctx(author: MagicMock) -> MagicMock:
    """The context of a command ``author`` uses; replies are recorded."""
    ctx = MagicMock(spec=commands.Context)
    ctx.guild = author.guild
    ctx.author = author
    ctx.channel = MagicMock(spec=discord.TextChannel)
    ctx.command = MagicMock(spec=commands.Command)
    ctx.send = AsyncMock()
    return ctx


def make_context(
    bot: DuelBot, author: MagicMock, events: list[str], *, slash: bool
) -> commands.Context[Any]:
    """A real context of a command ``author`` uses, prefix or slash.

    ``events`` records the typing indicator that a prefix command shows, or
    the deferral that a slash command sends instead. Replies are recorded by
    an ``AsyncMock`` in place of ``send``.
    """

    async def send_typing(channel_id: int) -> None:
        events.append('typing')

    async def defer(*, ephemeral: bool = False) -> None:
        events.append('deferred')

    channel = MagicMock(spec=discord.TextChannel, id=1)
    channel._state = SimpleNamespace(http=SimpleNamespace(send_typing=send_typing))
    message = MagicMock(
        spec=discord.Message, guild=author.guild, author=author, channel=channel
    )
    message._state = SimpleNamespace(loop=asyncio.get_running_loop())
    interaction = None
    if slash:
        interaction = MagicMock(spec=discord.Interaction, client=bot)
        interaction.is_expired.return_value = False
        interaction.response.is_done.return_value = False
        interaction.response.defer = defer
    ctx: commands.Context[Any] = commands.Context(
        message=message,
        bot=bot,
        view=StringView(''),
        prefix='/' if slash else ';',
        interaction=interaction,
    )
    ctx.send = AsyncMock()  # type: ignore[method-assign]
    return ctx


async def add_duel(
    user_db: UserDbConn,
    problem: cf.Problem,
    challenger: int,
    challengee: int,
    status: Duel,
    *,
    start: float | None = None,
) -> int:
    """A new duel: pending, ongoing since ``start``, or finished 5 minutes
    after ``start`` and won by its challenger.
    """
    duelid = await user_db.duels.create_duel(
        challenger,
        challengee,
        time.time(),
        problem,
        DuelType.OFFICIAL,
        guild_id=None,
        challenger_handle=None,
        challengee_handle=None,
    )
    assert duelid is not None
    if status is Duel.PENDING:
        return duelid
    start = time.time() if start is None else start
    await user_db.duels.start_duel(duelid, start)
    if status is Duel.COMPLETE:
        await user_db.duels.complete_duel(
            duelid, Winner.CHALLENGER, start + 300, dtype=DuelType.UNOFFICIAL
        )
    return duelid


def sent(ctx: MagicMock) -> tuple[str | None, discord.Embed]:
    """The text and embed of the one reply to ``ctx``."""
    ctx.send.assert_awaited_once()
    args, kwargs = ctx.send.await_args
    embed = kwargs['embed']
    assert isinstance(embed, discord.Embed)
    return (args[0] if args else None), embed


def duel_ids(embed: discord.Embed) -> list[int]:
    """The ids of the duels on a page of duel recent, in order."""
    assert embed.description is not None
    return [int(line.split(':', 1)[0]) for line in embed.description.splitlines()]


def shown_pairs(ctx: MagicMock) -> list[tuple[str, str]]:
    """The duelists of each duel that duel ongoing showed, in order."""
    content, embed = sent(ctx)
    assert content == 'Ongoing duels in this server'
    assert embed.description is not None
    pairs = []
    for line in embed.description.splitlines():
        found = ONGOING_LINE.match(line)
        assert found is not None, line
        pairs.append((found[1], found[2]))
    return pairs


# Who may use each command


def test_the_access_rules_alone_decide_who_uses_each_command(cog: Dueling) -> None:
    # duel register and duel _invalidate checked TLE's roles themselves. The
    # rule table now decides, so that /help offers what the member can use.
    checked = {
        command.qualified_name: command.checks
        for command in cog.walk_commands()
        if command.checks
    }

    assert checked == {'duel selfregister': [check_if_allow_self_register]}


def test_self_registration_can_still_be_switched_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, 'ALLOW_DUEL_SELF_REGISTER', False)

    with pytest.raises(DuelCogError) as refused:
        check_if_allow_self_register(MagicMock(spec=commands.Context))

    assert str(refused.value) == (
        'Self-registration is switched off. Ask a moderator to register you.'
    )


@pytest.mark.parametrize('name', ['duel', 'selfregister'])
def test_the_help_says_who_registers_you_while_self_registration_is_off(
    name: str,
) -> None:
    # As it is unless .env switches it on: the help used to send members to
    # /duel selfregister alone, which then refused them.
    description, _ = split_help(getattr(Dueling, name).help)

    assert 'ask a moderator to register you' in description


# Texts


async def test_declining_mentions_both_duelists(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    ctx = make_ctx(members[BOB])

    await type(cog).decline.callback(cog, ctx)

    _, embed = sent(ctx)
    # Mentions, not code spans that show their raw text.
    assert embed.description == f'<@{BOB}> declined a challenge by <@{ALICE}>.'
    assert await user_db.duels.check_duel_decline(BOB) is None


async def test_withdrawing_mentions_both_duelists(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    ctx = make_ctx(members[ALICE])

    await type(cog).withdraw.callback(cog, ctx)

    _, embed = sent(ctx)
    assert embed.description == f'<@{ALICE}> withdrew a challenge to <@{BOB}>.'
    assert await user_db.duels.check_duel_withdraw(ALICE) is None


@pytest.mark.parametrize(
    ('name', 'quoted'),
    [
        ('challenge', f'rated about {-duel._DUEL_RATING_DELTA} below the lower'),
        ('challenge', 'a rating: a multiple of 100 from 800 to 3500.'),
        (
            'challenge',
            'The challenge expires after '
            f'{cf_common.pretty_time_format(duel._DUEL_EXPIRY_TIME)}.',
        ),
        (
            'draw',
            'once the duel has lasted '
            f'{cf_common.pretty_time_format(duel._DUEL_NO_DRAW_TIME)}.',
        ),
        (
            'invalidate',
            'You can invalidate a duel only in its first '
            f'{cf_common.pretty_time_format(duel._DUEL_INVALIDATE_TIME)}.',
        ),
    ],
)
def test_the_help_quotes_the_numbers_the_cog_uses(name: str, quoted: str) -> None:
    # As /help shows it: the lines of a paragraph joined.
    description, examples = split_help(getattr(Dueling, name).help)

    assert quoted in description
    assert examples


async def test_invalidating_too_late_says_how_long_a_duel_allows(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The window comes from the constant, whatever it is.
    monkeypatch.setattr(duel, '_DUEL_INVALIDATE_TIME', 5 * 60)
    await add_duel(
        user_db, problem, ALICE, BOB, Duel.ONGOING, start=time.time() - 6 * 60
    )

    with pytest.raises(DuelCogError) as refused:
        await type(cog).invalidate.callback(cog, make_ctx(members[ALICE]))

    assert str(refused.value) == (
        f'<@{ALICE}>, you can invalidate a duel only in its first 5 minutes.'
    )
    assert await user_db.duels.check_duel_complete(ALICE) is not None


async def test_invalidating_in_time_ends_the_duel(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=time.time())
    ctx = make_ctx(members[BOB])

    await type(cog).invalidate.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(
        f'Duel between <@{ALICE}> and <@{BOB}> has been invalidated.'
    )
    assert await user_db.duels.check_duel_complete(ALICE) is None


async def test_ending_a_duel_that_already_ended_says_so(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE)

    guild = members[BOB].guild
    with pytest.raises(DuelCogError) as refused:
        await cog._complete_duel(
            duelid,
            Winner.CHALLENGEE,
            await cog._duelist(guild, BOB),
            await cog._duelist(guild, ALICE),
            time.time(),
            1,
            DuelType.OFFICIAL,
        )

    assert str(refused.value) == 'This duel has already ended.'


async def test_a_failure_while_ending_a_duel_changes_nothing(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    make_user: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The duel's result and both ratings are one change.
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING)
    guild = members[ALICE].guild
    alice = await cog._duelist(guild, ALICE)
    bob = await cog._duelist(guild, BOB)

    async def end() -> None:
        await cog._complete_duel(
            duelid,
            Winner.CHALLENGER,
            alice,
            bob,
            time.time(),
            1,
            DuelType.OFFICIAL,
        )

    # Two ratings read, then the duel and both ratings written.
    assert await fails_cleanly_at_every_statement(user_db.database, end) == 5
    ratings = await user_db.database.fetchall(
        'SELECT user_id, rating FROM duelist WHERE user_id IN (?, ?)', (ALICE, BOB)
    )
    assert sorted(tuple(row) for row in ratings) == [(ALICE, 1530), (BOB, 1470)]


# duel recent and duel ongoing: this server's duels only


async def test_recent_shows_the_latest_duels_between_this_server_s_members(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    alice_bob = await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=10)
    bob_carol = await add_duel(user_db, problem, BOB, CAROL, Duel.COMPLETE, start=20)
    # Newer duels, with a member of another server or between two of them,
    # more than the list holds.
    await add_duel(user_db, problem, ALICE, XAVIER, Duel.COMPLETE, start=30)
    await add_duel(user_db, problem, XAVIER, DAVE, Duel.COMPLETE, start=40)
    for start in range(50, 50 + duel._RECENT_DUELS + 1):
        await add_duel(user_db, problem, XAVIER, YVONNE, Duel.COMPLETE, start=start)
    # An ongoing duel isn't finished yet.
    await add_duel(user_db, problem, CAROL, DAVE, Duel.ONGOING, start=100)
    ctx = make_ctx(members[ERIN])

    await type(cog).recent.callback(cog, ctx)

    content, embed = sent(ctx)
    assert content == 'Recent duels in this server'
    assert duel_ids(embed) == [bob_carol, alice_bob]


async def test_recent_shows_at_most_its_number_of_duels_the_newest_first(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pairs = [(ALICE, BOB), (CAROL, DAVE), (ERIN, ALICE), (BOB, CAROL)]
    duels = [
        await add_duel(user_db, problem, *pairs[n % 4], Duel.COMPLETE, start=n)
        for n in range(duel._RECENT_DUELS + 2)
    ]
    shown: list[int] = []

    async def paginate(
        channel: Any, pages: list[paginator.Page], **kwargs: Any
    ) -> None:
        # Every page, not only the first that is sent.
        for _, embed in pages:
            shown.extend(duel_ids(embed))

    monkeypatch.setattr(paginator, 'paginate', paginate)

    await type(cog).recent.callback(cog, make_ctx(members[ALICE]))

    assert shown == duels[::-1][: duel._RECENT_DUELS]


async def test_recent_without_duels_in_this_server_says_so(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    await add_duel(user_db, problem, ALICE, XAVIER, Duel.COMPLETE, start=10)

    with pytest.raises(DuelCogError, match='^There are no duels to show.$'):
        await type(cog).recent.callback(cog, make_ctx(members[ALICE]))


@pytest.fixture
async def ongoing(
    user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    """Duels going on between members, with a member of another server, and
    between members of another server.
    """
    now = time.time()
    await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=now - 60)
    await add_duel(user_db, problem, CAROL, DAVE, Duel.ONGOING, start=now - 120)
    await add_duel(user_db, problem, ERIN, XAVIER, Duel.ONGOING, start=now - 180)
    await add_duel(user_db, problem, YVONNE, ZACK, Duel.ONGOING, start=now - 240)


@pytest.mark.usefixtures('ongoing')
async def test_ongoing_shows_the_duels_between_this_server_s_members(
    cog: Dueling, members: dict[int, Any]
) -> None:
    ctx = make_ctx(members[ALICE])

    # Without a member, every duel here, not only that of the member asking.
    await type(cog).ongoing.callback(cog, ctx)

    assert shown_pairs(ctx) == [('alice', 'bob'), ('carol', 'dave')]


@pytest.mark.usefixtures('ongoing')
async def test_ongoing_with_a_member_shows_their_duel_alone(
    cog: Dueling, members: dict[int, Any]
) -> None:
    ctx = make_ctx(members[ALICE])

    await type(cog).ongoing.callback(cog, ctx, members[DAVE])

    assert shown_pairs(ctx) == [('carol', 'dave')]


@pytest.mark.usefixtures('ongoing')
async def test_ongoing_with_a_member_without_a_duel_here_says_so(
    cog: Dueling, members: dict[int, Any]
) -> None:
    # Erin's duel is with a member of another server.
    with pytest.raises(DuelCogError) as refused:
        await type(cog).ongoing.callback(cog, make_ctx(members[ALICE]), members[ERIN])

    assert str(refused.value) == f'<@{ERIN}> has no ongoing duel in this server.'


async def test_ongoing_without_duels_in_this_server_says_so(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    await add_duel(user_db, problem, ALICE, XAVIER, Duel.ONGOING)

    with pytest.raises(DuelCogError) as refused:
        await type(cog).ongoing.callback(cog, make_ctx(members[BOB]))

    assert str(refused.value) == 'There are no ongoing duels in this server.'


def collect_pages(monkeypatch: pytest.MonkeyPatch) -> list[paginator.Page]:
    """Every page that paginate is given, not only the first one sent."""
    pages: list[paginator.Page] = []

    async def paginate(
        channel: Any, given: list[paginator.Page], **kwargs: Any
    ) -> None:
        pages.extend(given)

    monkeypatch.setattr(paginator, 'paginate', paginate)
    return pages


async def test_history_looks_up_each_member_once_however_many_duels(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for start in range(9):
        opponent = (BOB, CAROL)[start % 2]
        await add_duel(user_db, problem, ALICE, opponent, Duel.COMPLETE, start=start)
    pages = collect_pages(monkeypatch)

    async def show() -> None:
        pages.clear()
        await type(cog).history.callback(cog, make_ctx(members[ALICE]))

    # The duels, then the handle of each of the three members.
    assert await fails_cleanly_at_every_statement(user_db.database, show) == 4
    lines = [line for _, embed in pages for line in embed.description.splitlines()]
    assert len(lines) == 9
    assert all('won by [alice]' in line for line in lines)
    assert sum('vs [bob]' in line for line in lines) == 5


async def test_ranklist_lists_this_servers_duelists_who_finished_a_duel(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=10)
    await add_duel(user_db, problem, CAROL, XAVIER, Duel.COMPLETE, start=20)
    await add_duel(user_db, problem, CAROL, ALICE, Duel.COMPLETE, start=30)
    # Dave and Erin haven't finished one; Xavier isn't a member here.
    await add_duel(user_db, problem, DAVE, ERIN, Duel.ONGOING, start=40)
    for user_id, rating in ((ALICE, 1600), (BOB, 1400), (CAROL, 1700)):
        await user_db.database.execute(
            'UPDATE duelist SET rating = ? WHERE user_id = ?', (rating, user_id)
        )
    pages = collect_pages(monkeypatch)

    async def show() -> None:
        pages.clear()
        await type(cog).ranklist.callback(cog, make_ctx(members[ERIN]))

    # One query, whatever the number of duelists.
    assert await fails_cleanly_at_every_statement(user_db.database, show) == 1
    [(title, embed)] = pages
    assert title == 'List of duelists'
    rows = [line.split() for line in embed.description.splitlines()[3:-1]]
    assert [(row[1], row[2], row[3]) for row in rows] == [
        ('carol', 'carol', '1700'),
        ('alice', 'alice', '1600'),
        ('bob', 'bob', '1400'),
    ]


# Cooldowns, and slash commands that need more than 3 seconds


@pytest.mark.parametrize(
    ('name', 'cooldown'),
    [
        ('challenge', 'Once every 20 seconds for each member'),
        ('complete', 'Once every 10 seconds for each member'),
        ('rating', 'Once every 20 seconds for each member'),
    ],
)
def test_commands_that_ask_codeforces_or_plot_have_cooldowns(
    name: str, cooldown: str
) -> None:
    assert describe_cooldown(getattr(Dueling, name)) == cooldown


@pytest.mark.parametrize('name', ['challenge', 'rating'])
def test_a_mistyped_command_spends_no_cooldown(name: str) -> None:
    # discord.py parses the arguments first, and counts the use only then.
    assert getattr(Dueling, name).cooldown_after_parsing


@pytest.mark.parametrize(
    ('challenger', 'opponent', 'refusal'),
    [
        (ERIN, BOB, 'you are not a registered duelist!'),
        (BOB, ERIN, 'is not a registered duelist!'),
        (BOB, BOB, 'you cannot challenge yourself!'),
        (ALICE, BOB, 'you are currently in a duel!'),
        (CAROL, ALICE, 'is currently in a duel!'),
    ],
    ids=[
        'not a duelist',
        'opponent not a duelist',
        'yourself',
        'in a duel',
        'opponent in a duel',
    ],
)
async def test_a_refused_challenge_asks_codeforces_nothing(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    challenger: int,
    opponent: int,
    refusal: str,
) -> None:
    # Codeforces is asked through one limiter for the whole bot, so refused
    # challenges, as repeated ones are, must not queue requests there.
    await add_duel(user_db, problem, ALICE, DAVE, Duel.PENDING)
    await user_db.database.execute('DELETE FROM duelist WHERE user_id = ?', (ERIN,))
    status = AsyncMock(return_value=[])
    monkeypatch.setattr(cf.user, 'status', status)
    monkeypatch.setattr(cf_common, 'resolve_handles', AsyncMock())
    ctx = make_ctx(members[challenger])

    with pytest.raises(DuelCogError, match=refusal):
        await type(cog).challenge.callback(cog, ctx, members[opponent])

    status.assert_not_awaited()
    ctx.send.assert_not_awaited()


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_complete_shows_it_is_working_before_it_asks_codeforces(
    bot: DuelBot,
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    slash: bool,
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=time.time())
    events: list[str] = []

    async def status(*, handle: str) -> list[cf.Submission]:
        events.append(f'asked Codeforces about {handle}')
        return []

    monkeypatch.setattr(cf.user, 'status', status)
    ctx = make_context(bot, members[ALICE], events, slash=slash)

    await type(cog).complete.callback(cog, ctx)

    # A slash command has 3 seconds to answer, so it defers first.
    working = 'deferred' if slash else 'typing'
    assert events == [
        working,
        'asked Codeforces about alice',
        'asked Codeforces about bob',
    ]
    send = ctx.send
    assert isinstance(send, AsyncMock)
    send.assert_awaited_once_with('Nobody solved the problem yet.')


@pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])
async def test_complete_outside_a_duel_answers_at_once(
    bot: DuelBot, cog: Dueling, members: dict[int, Any], slash: bool
) -> None:
    events: list[str] = []
    ctx = make_context(bot, members[ALICE], events, slash=slash)

    with pytest.raises(DuelCogError, match='you are not in a duel'):
        await type(cog).complete.callback(cog, ctx)

    assert events == []


# The rating of a challenge


RATING_REFUSAL = (
    'Give at most one rating, a multiple of 100 from 800 to 3500.'
    ' Tags start with + or ~.'
)


class CountingProblemCache:
    """A problem cache that counts how often its problems are read."""

    find = ProblemCache.find

    def __init__(self, problems: list[cf.Problem]) -> None:
        self._problems = problems
        self.reads = 0
        self.problem_by_key: dict[Any, cf.Problem] = {}
        self.problem_by_name = {problem.name: problem for problem in problems}

    @property
    def problems(self) -> list[cf.Problem]:
        self.reads += 1
        return self._problems


@pytest.fixture
def status(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Codeforces' answer about a member's submissions: none."""
    status = AsyncMock(return_value=[])
    monkeypatch.setattr(cf.user, 'status', status)
    return status


@pytest.fixture
def resolve_handles(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    resolve_handles = AsyncMock()
    monkeypatch.setattr(cf_common, 'resolve_handles', resolve_handles)
    return resolve_handles


@pytest.fixture
def offer(
    bot: DuelBot,
    status: AsyncMock,
    resolve_handles: AsyncMock,
    make_problem: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., CountingProblemCache]:
    """Makes the problem set: a problem of each rating given, named after it."""

    def offer(*ratings: int | None) -> CountingProblemCache:
        cache = CountingProblemCache(
            [make_problem(name=f'P{rating}', rating=rating) for rating in ratings]
        )
        bot.cf_cache.problem_cache = cache
        return cache

    monkeypatch.setattr(cf_common, 'cf_cache', bot.cf_cache)
    return offer


@pytest.mark.parametrize(
    ('first', 'second', 'refusal'),
    [
        ((ALICE, CAROL), (BOB, CAROL), f'<@{CAROL}> is currently in a duel!'),
        ((ALICE, BOB), (ALICE, CAROL), f'<@{ALICE}>, you are currently in a duel!'),
    ],
    ids=['one opponent', 'one challenger'],
)
async def test_two_challenges_at_once_with_one_member_make_one_duel(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    monkeypatch: pytest.MonkeyPatch,
    first: tuple[int, int],
    second: tuple[int, int],
    refusal: str,
) -> None:
    # Both pass the first check before either is stored: Codeforces is asked
    # in between.
    offer(2500)
    both_asked = asyncio.Event()
    calls = 0

    async def status(*, handle: str) -> list[cf.Submission]:
        nonlocal calls
        calls += 1
        if calls == 2:  # the second challenge's first question
            both_asked.set()
        await both_asked.wait()
        return []

    monkeypatch.setattr(cf.user, 'status', status)
    contexts = [make_ctx(members[challenger]) for challenger, _ in (first, second)]

    results = await asyncio.gather(
        *(
            type(cog).challenge.callback(cog, ctx, members[opponent], '2500')
            for ctx, (_, opponent) in zip(contexts, (first, second), strict=False)
        ),
        return_exceptions=True,
    )

    # Either may be first; the other is refused.
    assert sorted(map(str, results)) == sorted(['None', refusal])
    assert await stored_duels(user_db) == [('P2500', DuelType.OFFICIAL)]
    assert sorted(ctx.send.await_count for ctx in contexts) == [0, 1]


async def test_a_challenger_who_just_left_still_challenges(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
) -> None:
    # A command run just after leaving: discord.py gives a User, and a
    # challenge needs only the challenger's id and mention.
    offer(1600)
    ctx = make_ctx(members[ALICE])
    ctx.author = MagicMock(spec=discord.User, id=ALICE, mention='<@alice>')

    await challenge_bob(cog, ctx, '1600')

    assert [name for name, _ in await stored_duels(user_db)] == ['P1600']


async def test_a_handle_unlinked_during_a_challenge_is_named(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    resolve_handles: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Bob's handle goes after it was resolved, before it is read again.
    real = user_db.handles.get_handle

    async def get_handle(user_id: int, guild_id: int) -> str | None:
        return None if user_id == BOB else await real(user_id, guild_id)

    monkeypatch.setattr(user_db.handles, 'get_handle', get_handle)
    ctx = make_ctx(members[ALICE])

    with pytest.raises(cf_common.HandleNotRegisteredError, match=str(BOB)):
        await challenge_bob(cog, ctx)

    status.assert_not_awaited()
    assert await stored_duels(user_db) == []


async def challenge_bob(cog: Dueling, ctx: MagicMock, *args: str) -> None:
    """Challenge Bob with the arguments ``args``."""
    bob = ctx.guild.get_member(BOB)
    await type(cog).challenge.callback(cog, ctx, bob, *args)


async def stored_duels(user_db: UserDbConn) -> list[tuple[str, DuelType]]:
    """The problem and type of every duel stored."""
    return [
        (name, DuelType(dtype))
        for name, dtype in await user_db.database.fetchall(
            'SELECT problem_name, type FROM duel'
        )
    ]


@pytest.mark.parametrize(
    'args',
    [
        ('0',),
        ('400',),
        ('700',),
        ('799',),
        ('801',),
        ('1550',),
        ('3499',),
        ('3501',),
        ('3600',),
        ('9' * 4000,),
        ('-1600',),
        ('1600.0',),
        ('1e3',),
        ('1_600',),
        ('01600',),
        ('²',),  # a superscript 2
        ('１６００',),  # 1600 in fullwidth digits
        (' 1600',),
        ('greedy',),
        ('1600', '1700'),
        ('+dp', '1600', 'greedy'),
    ],
    ids=lambda args: ascii(' '.join(args)[:20]),
)
async def test_a_challenge_with_anything_but_a_rating_and_tags_is_refused(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    status: AsyncMock,
    resolve_handles: AsyncMock,
    args: tuple[str, ...],
) -> None:
    cache = offer(800, 1600)
    ctx = make_ctx(members[ALICE])

    with pytest.raises(DuelCogError) as refused:
        await challenge_bob(cog, ctx, *args)

    assert str(refused.value) == RATING_REFUSAL
    resolve_handles.assert_not_awaited()
    status.assert_not_awaited()
    assert cache.reads == 0
    assert await stored_duels(user_db) == []
    # It cost nothing, so it doesn't hold the member back.
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


@pytest.mark.parametrize('tag', ['+', '~'])
async def test_a_challenge_with_an_empty_tag_is_answered_and_costs_no_wait(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    status: AsyncMock,
    resolve_handles: AsyncMock,
    tag: str,
) -> None:
    offer(800, 1600)
    ctx = make_ctx(members[ALICE])

    with pytest.raises(cf_common.ParamParseError) as refused:
        await challenge_bob(cog, ctx, '+dp', tag)
    await cog.cog_command_error(ctx, refused.value)

    # Answered by the cog, not left to the bot's handler, which would log it.
    assert getattr(refused.value, 'handled', False)
    assert ctx.send.await_args.kwargs['embed'].description == (
        'Problem tag cannot be empty.'
    )
    resolve_handles.assert_not_awaited()
    status.assert_not_awaited()
    assert await stored_duels(user_db) == []
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_a_challenge_skips_an_empty_argument(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
) -> None:
    offer(800, 1600)
    ctx = make_ctx(members[ALICE])

    await challenge_bob(cog, ctx, '', '1600', '')

    assert [name for name, _ in await stored_duels(user_db)] == ['P1600']


@pytest.mark.parametrize('rating', [800, 900, 3400, 3500])
async def test_a_challenge_takes_ratings_up_to_each_bound(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    rating: int,
) -> None:
    offer(800, 900, 3400, 3500)
    ctx = make_ctx(members[ALICE])

    await challenge_bob(cog, ctx, str(rating))

    assert [name for name, _ in await stored_duels(user_db)] == [f'P{rating}']
    assert f'{rating} rated duel!' in ctx.send.await_args.args[0]
    ctx.command.reset_cooldown.assert_not_called()


@pytest.mark.parametrize(
    'args',
    [
        ('1600', '+dp', '~math'),
        ('+dp', '1600', '~math'),
        ('+dp', '~math', '1600'),
    ],
)
async def test_tags_go_before_or_after_the_rating(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    make_problem: Any,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    # The last candidate is chosen, so one let through by mistake would be.
    monkeypatch.setattr(duel.random, 'randrange', lambda stop: stop - 1)
    offer().problems.extend(
        [
            make_problem(name='wanted', rating=1600, tags=['dp']),
            make_problem(name='no tag', rating=1600),
            make_problem(name='left out', rating=1600, tags=['dp', 'math']),
        ]
    )

    await challenge_bob(cog, make_ctx(members[ALICE]), *args)

    assert await stored_duels(user_db) == [('wanted', DuelType.UNOFFICIAL)]


def contests_by_id(bot: DuelBot, make_contest: Any, **by_id: tuple[str, int]) -> None:
    """Make the contest cache give contest ``c<id>`` the name and start given."""

    def get_contest(contest_id: int | None) -> cf.Contest:
        name, start = by_id[f'c{contest_id}']
        contest: cf.Contest = make_contest(
            id=contest_id, name=name, startTimeSeconds=start
        )
        return contest

    bot.cf_cache.contest_cache.get_contest = get_contest


@pytest.mark.parametrize(
    ('draw', 'chosen'),
    [(lambda stop: stop - 1, 'newest'), (lambda stop: 0, 'oldest')],
    ids=['last', 'first'],
)
async def test_the_draw_picks_among_candidates_by_contest_start(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    make_problem: Any,
    make_contest: Any,
    monkeypatch: pytest.MonkeyPatch,
    draw: Callable[[int], int],
    chosen: str,
) -> None:
    # Sorted by their contests' start, oldest first; the draw leans to the
    # end, so newer problems are likelier.
    monkeypatch.setattr(duel.random, 'randrange', draw)
    contests_by_id(
        bot,
        make_contest,
        c1=('Round 1', 300),
        c2=('Round 2', 100),
        c3=('Round 3', 200),
    )
    offer().problems.extend(
        [
            make_problem(name='newest', contestId=1, rating=1600),
            make_problem(name='oldest', contestId=2, rating=1600),
            make_problem(name='middle', contestId=3, rating=1600),
        ]
    )

    await challenge_bob(cog, make_ctx(members[ALICE]), '1600')

    assert await stored_duels(user_db) == [(chosen, DuelType.OFFICIAL)]


@pytest.mark.parametrize('excluded', ['written', 'nonstandard'])
async def test_a_challenge_skips_its_duelists_contests_and_odd_ones(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    make_problem: Any,
    make_contest: Any,
    monkeypatch: pytest.MonkeyPatch,
    excluded: str,
) -> None:
    # The excluded problem is the newest, so it would be drawn if let through.
    monkeypatch.setattr(duel.random, 'randrange', lambda stop: stop - 1)
    monkeypatch.setattr(cf_common, '_contest_id_to_writers_map', {2: ['bob']})
    contests_by_id(
        bot,
        make_contest,
        c1=('Round 1', 100),
        c2=('Round 2', 300),  # Bob wrote it
        c3=('April Fools Day Contest', 300),
    )
    offer().problems.extend(
        [
            make_problem(name='fine', contestId=1, rating=1600),
            make_problem(
                name=excluded, contestId=2 if excluded == 'written' else 3, rating=1600
            ),
        ]
    )

    await challenge_bob(cog, make_ctx(members[ALICE]), '1600')

    assert await stored_duels(user_db) == [('fine', DuelType.OFFICIAL)]


@pytest.mark.parametrize(
    ('lower', 'rating'),
    [
        (None, 800),
        (900, 800),
        (1200, 800),
        (1300, 900),
        (3900, 3500),
        (4000, 3500),
    ],
)
async def test_the_default_rating_is_one_that_problems_have(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    make_user: Any,
    offer: Callable[..., CountingProblemCache],
    lower: int | None,
    rating: int,
) -> None:
    await user_db.handles.cache_cf_user(make_user(handle='alice', rating=4000))
    await user_db.handles.cache_cf_user(make_user(handle='bob', rating=lower))
    offer(800, 900, 3400, 3500)
    ctx = make_ctx(members[ALICE])

    await challenge_bob(cog, ctx)

    assert await stored_duels(user_db) == [(f'P{rating}', DuelType.OFFICIAL)]
    assert f'{rating} rated duel!' in ctx.send.await_args.args[0]


@pytest.mark.parametrize(
    ('rating', 'dtype'),
    [(2500, DuelType.OFFICIAL), (2600, DuelType.OFFICIAL), (2700, DuelType.UNOFFICIAL)],
)
async def test_a_rating_above_the_default_makes_the_duel_unofficial(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
    rating: int,
    dtype: DuelType,
) -> None:
    # Both members are rated 3000.
    offer(rating)

    await challenge_bob(cog, make_ctx(members[ALICE]), str(rating))

    assert await stored_duels(user_db) == [(f'P{rating}', dtype)]


async def test_a_challenge_falls_back_to_the_hardest_easier_problem(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    offer: Callable[..., CountingProblemCache],
    make_problem: Any,
) -> None:
    # In no order, with gaps; a problem may have no rating.
    cache = offer(900, None, 1700, 1300, 1600)
    status.return_value = [
        SimpleNamespace(problem=make_problem(name='P1600'), verdict='WRONG_ANSWER')
    ]

    await challenge_bob(cog, make_ctx(members[ALICE]), '1600')

    assert await stored_duels(user_db) == [('P1300', DuelType.OFFICIAL)]
    assert cache.reads == 1


async def test_a_challenge_keeps_its_server_and_the_handles_linked_there(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    offer: Callable[..., CountingProblemCache],
) -> None:
    offer(1600)

    await challenge_bob(cog, make_ctx(members[ALICE]), '1600')

    row = await user_db.database.fetchone(
        'SELECT guild_id, challenger_handle, challengee_handle FROM duel'
    )
    assert row is not None and tuple(row) == (GUILD_ID, 'alice', 'bob')


@pytest.mark.parametrize('ratings', [(), (None,), (1700, 3500), (800, 1600)], ids=str)
async def test_a_challenge_without_a_problem_says_so(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    offer: Callable[..., CountingProblemCache],
    make_problem: Any,
    ratings: tuple[int | None, ...],
) -> None:
    cache = offer(*ratings)
    status.return_value = [
        SimpleNamespace(problem=make_problem(name=f'P{rating}'), verdict='OK')
        for rating in (800, 1600)
    ]
    ctx = make_ctx(members[ALICE])

    with pytest.raises(DuelCogError) as refused:
        await challenge_bob(cog, ctx, '1600')

    assert str(refused.value) == (
        f'No unsolved 1600 rated problems left for <@{ALICE}> vs <@{BOB}>.'
    )
    assert cache.reads == 1
    assert await stored_duels(user_db) == []
    # Codeforces was asked, so the cooldown stays.
    assert status.await_count == 2
    ctx.command.reset_cooldown.assert_not_called()


# The buttons of a challenge follow their commands' access rules


BUTTONS = [
    ('accept_button', 'duel accept', BOB),
    ('decline_button', 'duel decline', BOB),
    ('withdraw_button', 'duel withdraw', ALICE),
]
# Where each button leaves the challenge when it works.
AFTER = {
    'accept_button': Duel.ONGOING,
    'decline_button': Duel.DECLINED,
    'withdraw_button': Duel.WITHDRAWN,
}


def press_by(bot: DuelBot, member: MagicMock) -> MagicMock:
    """A press of a button of a challenge, by ``member`` in the server."""
    interaction = MagicMock(spec=discord.Interaction)
    interaction.client = bot
    interaction.guild_id = GUILD_ID
    interaction.guild = member.guild
    interaction.user = member
    interaction.channel = MagicMock(spec=discord.TextChannel)
    interaction.channel.send = AsyncMock()
    interaction.is_expired.return_value = False
    interaction.response.is_done.return_value = False
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    return interaction


def answered(interaction: MagicMock) -> str | None:
    """The text of the one private alert that answered ``interaction``."""
    send = interaction.response.send_message
    send.assert_awaited_once()
    assert send.await_args.kwargs['ephemeral'] is True
    embed = send.await_args.kwargs['embed']
    assert embed.to_dict() == embed_alert(embed.description).to_dict()
    description: str | None = embed.description
    return description


async def status_of(user_db: UserDbConn, duelid: int) -> Duel:
    row = await user_db.database.fetchone(
        'SELECT status FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None
    return Duel(row[0])


async def limit(bot: DuelBot, key: str, new: Limit) -> None:
    """Set this server's limit ``key``, as /access limit does."""
    await bot.access.change(GUILD_ID, lambda settings: settings.with_limit(key, new))


async def press(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    button: str,
    member: MagicMock,
) -> tuple[int, MagicMock]:
    """Challenge Bob for Alice, and have ``member`` press ``button`` under the
    challenge: the duel's id and the press.
    """
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    view = DuelChallengeView(
        Dueling(bot),
        duelid,
        ALICE,
        BOB,
        problem,
        expires_at=time.time() + 60,
        timeout=60,
    )
    interaction = press_by(bot, member)
    with patch('tle.cogs.duel.asyncio.sleep', new_callable=AsyncMock):
        await getattr(view, button).callback(interaction)
    return duelid, interaction


@pytest.mark.parametrize(('button', 'command', 'duelist'), BUTTONS)
async def test_a_button_of_a_switched_off_command_leaves_the_challenge(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    button: str,
    command: str,
    duelist: int,
) -> None:
    await limit(bot, command, Limit(off=True))

    duelid, interaction = await press(bot, user_db, problem, button, members[duelist])

    assert answered(interaction) == OFF_TEXT
    assert await status_of(user_db, duelid) is Duel.PENDING
    interaction.response.edit_message.assert_not_awaited()
    interaction.channel.send.assert_not_awaited()


@pytest.mark.parametrize(('button', 'command', 'duelist'), BUTTONS)
async def test_a_button_works_while_the_other_buttons_commands_are_off(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    button: str,
    command: str,
    duelist: int,
) -> None:
    for _, other, _ in BUTTONS:
        if other != command:
            await limit(bot, other, Limit(off=True))

    duelid, interaction = await press(bot, user_db, problem, button, members[duelist])

    assert await status_of(user_db, duelid) is AFTER[button]
    interaction.response.send_message.assert_not_awaited()
    interaction.response.edit_message.assert_awaited_once()


@pytest.mark.parametrize(
    ('roles', 'after'), [((), Duel.PENDING), (('Moderator',), Duel.DECLINED)]
)
async def test_a_button_is_for_those_its_command_is_for(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    guild: MagicMock,
    roles: tuple[str, ...],
    after: Duel,
) -> None:
    # This server keeps duels for its moderators.
    await limit(bot, 'duel *', Limit(who=Who.MODERATOR))
    bob = make_member(guild, BOB, *roles)

    duelid, interaction = await press(bot, user_db, problem, 'decline_button', bob)

    assert await status_of(user_db, duelid) is after
    if after is Duel.PENDING:
        assert answered(interaction) == NOT_ALLOWED_MESSAGE


# A duelist who left, has no handle here, or is only in another server, and a
# problem gone from the cache (issue #22)

SITUATIONS = ['left', 'no handle', 'other server', 'problem gone']
BOB_LINK = '[bob](https://codeforces.com/profile/bob)'


@pytest.fixture(params=SITUATIONS)
async def situation(
    request: pytest.FixtureRequest,
    guild: MagicMock,
    user_db: UserDbConn,
    members: dict[int, Any],
) -> str:
    """Which of the four it is: opponent_of() picks the opponent, and
    make_it_so() makes it true once the duel is stored.
    """
    return str(request.param)


def opponent_of(situation: str) -> int:
    """Alice's opponent in a situation: Xavier is only in another server."""
    return XAVIER if situation == 'other server' else BOB


async def make_it_so(
    situation: str, bot: DuelBot, user_db: UserDbConn, guild: MagicMock
) -> None:
    """Make the situation true, once the duel is stored."""
    if situation == 'left':
        del guild.members_by_id[BOB]
        # As the handles cog does: the handle is kept, marked inactive.
        await user_db.handles.set_inactive([(GUILD_ID, BOB)])
    elif situation == 'no handle':
        await user_db.handles.remove_handle('bob', GUILD_ID)
    elif situation == 'problem gone':
        bot.cf_cache.problem_cache.problem_by_name.clear()


def mention_of(situation: str) -> str:
    """How a message names the opponent: a mention only of a member here."""
    return {
        'left': BOB_LINK,
        'no handle': f'<@{BOB}>',
        'other server': f'member {XAVIER}',
        'problem gone': f'<@{BOB}>',
    }[situation]


def link_of(situation: str) -> str:
    """How a list names the opponent: their handle here, else their name if
    they are a member, else their ID.
    """
    return {
        'left': BOB_LINK,
        'no handle': 'bob',
        'other server': f'member {XAVIER}',
        'problem gone': BOB_LINK,
    }[situation]


def texts(ctx: MagicMock) -> list[str]:
    """What each reply to ``ctx`` said: its text, else its embed's text."""
    said = []
    for call in ctx.send.await_args_list:
        if call.args:
            said.append(call.args[0])
        else:
            said.append(call.kwargs['embed'].description)
    return said


@pytest.fixture
def no_start_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(duel, '_DUEL_START_DELAY', 0)


@pytest.mark.usefixtures('no_start_delay')
async def test_accept_starts_the_duel_whatever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(user_db, problem, other, ALICE, Duel.PENDING)
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await type(cog).accept.callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.ONGOING
    shown = mention_of(situation)
    assert texts(ctx)[0] == (
        f'Duel between {shown} and <@{ALICE}> starting in 0 seconds!'
    )
    content, embed = ctx.send.await_args.args[0], ctx.send.await_args.kwargs['embed']
    assert content == f'Starting duel: {shown} vs <@{ALICE}>'
    assert embed.title == 'A. Test Problem'
    assert embed.url == problem.url
    # Its rating is in the cache alone.
    fields = {field.name: field.value for field in embed.fields}
    assert fields == ({} if situation == 'problem gone' else {'Rating': '1500'})


@pytest.mark.parametrize('command', ['decline', 'withdraw'])
async def test_decline_and_withdraw_name_whoever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
    command: str,
) -> None:
    other = opponent_of(situation)
    if command == 'decline':
        duelid = await add_duel(user_db, problem, other, ALICE, Duel.PENDING)
    else:
        duelid = await add_duel(user_db, problem, ALICE, other, Duel.PENDING)
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await getattr(type(cog), command).callback(cog, ctx)

    shown = mention_of(situation)
    if command == 'decline':
        assert texts(ctx) == [f'<@{ALICE}> declined a challenge by {shown}.']
        assert await status_of(user_db, duelid) is Duel.DECLINED
    else:
        assert texts(ctx) == [f'<@{ALICE}> withdrew a challenge to {shown}.']
        assert await status_of(user_db, duelid) is Duel.WITHDRAWN


@pytest.mark.usefixtures('no_start_delay')
@pytest.mark.parametrize(
    ('button', 'status'),
    [
        ('accept_button', Duel.ONGOING),
        ('decline_button', Duel.DECLINED),
        ('withdraw_button', Duel.WITHDRAWN),
    ],
)
async def test_the_buttons_work_whatever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
    button: str,
    status: Duel,
) -> None:
    other = opponent_of(situation)
    # Alice presses: she is challenged, except when she withdraws.
    challenger, challengee = (
        (ALICE, other) if button == 'withdraw_button' else (other, ALICE)
    )
    duelid = await add_duel(user_db, problem, challenger, challengee, Duel.PENDING)
    view = DuelChallengeView(
        cog,
        duelid,
        challenger,
        challengee,
        problem,
        expires_at=time.time() + 60,
        timeout=60,
    )
    await make_it_so(situation, bot, user_db, guild)
    interaction = press_by(bot, members[ALICE])

    await getattr(view, button).callback(interaction)

    assert await status_of(user_db, duelid) is status
    sent_texts = [
        call.args[0] if call.args else call.kwargs['embed'].description
        for call in interaction.channel.send.await_args_list
    ]
    assert sent_texts
    assert all(mention_of(situation) in text for text in sent_texts)


def solved(make_submission: Any, problem: cf.Problem, at: int) -> cf.Submission:
    submission: cf.Submission = make_submission(
        problem=problem, verdict='OK', creationTimeSeconds=at
    )
    return submission


async def test_complete_judges_each_by_their_handle(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(user_db, problem, ALICE, other, Duel.ONGOING)
    await make_it_so(situation, bot, user_db, guild)
    status.side_effect = lambda handle: (
        [solved(make_submission, problem, int(time.time()) + 60)]
        if handle == 'alice'
        else []
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    if situation == 'no handle':
        # Bob linked no handle anywhere else: nothing to judge him by.
        with pytest.raises(DuelCogError) as refused:
            await type(cog).complete.callback(cog, ctx)
        assert str(refused.value) == (
            f'<@{BOB}> has no Codeforces handle linked in this server,'
            " so the duel can't be judged here."
        )
        status.assert_not_awaited()
        assert await status_of(user_db, duelid) is Duel.ONGOING
        return

    await type(cog).complete.callback(cog, ctx)

    # The one Xavier linked in his server; Bob's, kept after he left.
    judged = 'xavier' if situation == 'other server' else 'bob'
    assert [call.kwargs['handle'] for call in status.await_args_list] == [
        'alice',
        judged,
    ]
    assert await status_of(user_db, duelid) is Duel.COMPLETE
    [call] = ctx.send.await_args_list
    assert call.args[0] == f'<@{ALICE}> beat {mention_of(situation)} in a duel!'
    assert call.kwargs['embed'].description == (
        'Rating change after **[alice](https://codeforces.com/profile/alice)**'
        f' vs **{link_of(situation)}**:'
    )


async def test_a_draw_offered_by_whoever_is_gone_can_be_accepted(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(
        user_db, problem, ALICE, other, Duel.ONGOING, start=time.time() - 3600
    )
    # Offered before they left, or in their own server.
    assert await user_db.duels.offer_draw(duelid, other) == 1
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await type(cog).draw.callback(cog, ctx)

    assert texts(ctx) == [f'<@{ALICE}> accepted draw offer by {mention_of(situation)}.']
    row = await user_db.database.fetchone(
        'SELECT status, winner FROM duel WHERE id = ?', (duelid,)
    )
    assert (row.status, row.winner) == (Duel.COMPLETE, Winner.DRAW)


async def test_a_draw_can_be_offered_to_whoever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(
        user_db, problem, ALICE, other, Duel.ONGOING, start=time.time() - 3600
    )
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await type(cog).draw.callback(cog, ctx)
    await type(cog).draw.callback(cog, ctx)

    assert texts(ctx) == [
        f'<@{ALICE}> is offering a draw to {mention_of(situation)}!',
        f"<@{ALICE}>, you've already offered a draw.",
    ]
    offered = await user_db.database.fetchval(
        'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
    )
    assert offered == ALICE


async def test_a_duelist_invalidates_their_duel_whatever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(user_db, problem, ALICE, other, Duel.ONGOING)
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await type(cog).invalidate.callback(cog, ctx)

    assert texts(ctx) == [
        f'Duel between <@{ALICE}> and {mention_of(situation)} has been invalidated.'
    ]
    assert await status_of(user_db, duelid) is Duel.INVALID


async def test_a_moderator_invalidates_only_duels_linked_in_this_server(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    other = opponent_of(situation)
    duelid = await add_duel(user_db, problem, ALICE, other, Duel.ONGOING)
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ERIN])

    if situation in ('no handle', 'other server'):
        with pytest.raises(DuelCogError) as refused:
            await type(cog)._invalidate.callback(cog, ctx, members[ALICE])
        assert str(refused.value) == (
            f'{mention_of(situation)} has no Codeforces handle linked in this'
            " server, so their duel can't be invalidated here."
        )
        assert await status_of(user_db, duelid) is Duel.ONGOING
        return

    # Bob linked his handle here before he left.
    await type(cog)._invalidate.callback(cog, ctx, members[ALICE])

    assert await status_of(user_db, duelid) is Duel.INVALID


async def test_profile_names_whoever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
) -> None:
    await add_duel(
        user_db, problem, ALICE, opponent_of(situation), Duel.COMPLETE, start=100
    )
    await make_it_so(situation, bot, user_db, guild)
    ctx = make_ctx(members[ALICE])

    await type(cog).profile.callback(cog, ctx)

    _, embed = sent(ctx)
    fields = {field.name: field.value for field in embed.fields}
    problem_shown = f'**[Test Problem]({problem.url})**'
    if situation != 'problem gone':
        problem_shown += ' [1500]'
    assert fields['Fastest win'].startswith(
        f'{problem_shown} versus {link_of(situation)} '
    )


async def test_profile_of_a_duelist_without_a_handle_here(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=100)
    await user_db.handles.remove_handle('alice', GUILD_ID)
    fetch = AsyncMock()
    monkeypatch.setattr(user_db.handles, 'fetch_cf_user', fetch)
    ctx = make_ctx(members[ALICE])

    await type(cog).profile.callback(cog, ctx)

    _, embed = sent(ctx)
    assert embed.description.endswith(f'<@{ALICE}>')  # no handle to show
    assert embed.thumbnail.url is None
    fetch.assert_not_awaited()


@pytest.mark.usefixtures('no_start_delay')
async def test_accept_starts_a_duel_whose_contest_is_gone_too(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
) -> None:
    duelid = await add_duel(user_db, problem, BOB, ALICE, Duel.PENDING)

    def gone(contest_id: int) -> Any:
        raise ContestNotFound(contest_id)

    bot.cf_cache.problem_cache.problem_by_name.clear()
    bot.cf_cache.contest_cache.get_contest = gone
    ctx = make_ctx(members[ALICE])

    await type(cog).accept.callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.ONGOING
    embed = ctx.send.await_args.kwargs['embed']
    assert (embed.title, embed.description, embed.fields) == (
        'A. Test Problem',
        None,
        [],
    )


async def test_history_names_whoever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_duel(
        user_db, problem, ALICE, opponent_of(situation), Duel.COMPLETE, start=100
    )
    await make_it_so(situation, bot, user_db, guild)
    pages = collect_pages(monkeypatch)

    await type(cog).history.callback(cog, make_ctx(members[ALICE]))

    [(_, embed)] = pages
    rating = '' if situation == 'problem gone' else ' [1500]'
    assert embed.description.startswith(
        f'[Test Problem]({problem.url}){rating} won by'
        f' [alice](https://codeforces.com/profile/alice) vs {link_of(situation)} '
    )


@pytest.mark.parametrize('situation', ['no handle', 'problem gone'], indirect=True)
async def test_vshistory_ongoing_and_recent_name_whoever_is_gone(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    guild: MagicMock,
    members: dict[int, Any],
    situation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The members here; one who left, or of another server, can't be named,
    # and isn't in this server's lists.
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=100)
    await add_duel(user_db, problem, CAROL, DAVE, Duel.ONGOING)
    if situation == 'no handle':
        await user_db.handles.remove_handle('bob', GUILD_ID)
        await user_db.handles.remove_handle('dave', GUILD_ID)
    else:
        bot.cf_cache.problem_cache.problem_by_name.clear()
    pages = collect_pages(monkeypatch)
    ctx = make_ctx(members[ALICE])

    await type(cog).vshistory.callback(cog, ctx, members[BOB])
    await type(cog).recent.callback(cog, ctx)
    await type(cog).ongoing.callback(cog, ctx)

    versus, recent, ongoing = (embed.description for _, embed in pages)
    rating = '' if situation == 'problem gone' else ' [1500]'
    bob = link_of(situation)
    dave = (
        'dave'
        if situation == 'no handle'
        else '[dave](https://codeforces.com/profile/dave)'
    )
    assert f'{rating} won by [alice]' in versus and f' vs {bob} ' in versus
    assert f'{rating} won by [alice]' in recent and f' vs {bob} ' in recent
    assert ongoing.startswith(
        f'[carol](https://codeforces.com/profile/carol) vs {dave}:'
        f' [Test Problem]({problem.url}){rating} '
    )


async def test_ranklist_shows_a_dash_for_a_duelist_without_a_handle(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=100)
    await user_db.handles.remove_handle('bob', GUILD_ID)
    pages = collect_pages(monkeypatch)

    await type(cog).ranklist.callback(cog, make_ctx(members[ALICE]))

    [(_, embed)] = pages
    rows = [line.split() for line in embed.description.splitlines()[3:-1]]
    assert sorted((row[1], row[2]) for row in rows) == [
        ('alice', 'alice'),
        ('bob', '-'),
    ]


# Nothing is looked up once a change is saved, so nothing can fail after it


@pytest.fixture
def lookups_after_writes_fail(
    bot: DuelBot, user_db: UserDbConn, guild: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Make every lookup that can find something missing raise once a write
    has been made; the writes made, in order.
    """
    writes: list[str] = []

    def refuse(what: str) -> None:
        if writes:
            raise AssertionError(f'{what} looked up after {writes[0]}')

    for name in (
        'create_duel',
        'start_duel',
        'cancel_duel',
        'complete_duel',
        'invalidate_duel',
        'offer_draw',
    ):
        method = getattr(user_db.duels, name)

        async def write(*args: Any, _method: Any = method, _name: str = name) -> Any:
            writes.append(_name)
            return await _method(*args)

        monkeypatch.setattr(user_db.duels, name, write)
    for name in ('get_handle', 'get_handles_anywhere', 'fetch_cf_user'):
        method = getattr(user_db.handles, name)

        async def lookup(*args: Any, _method: Any = method, _name: str = name) -> Any:
            refuse(_name)
            return await _method(*args)

        monkeypatch.setattr(user_db.handles, name, lookup)
    members_by_id = guild.members_by_id

    def get_member(user_id: int) -> Any:
        refuse('get_member')
        return members_by_id.get(user_id)

    guild.get_member.side_effect = get_member

    class Problems(dict):  # type: ignore[type-arg]
        def __getitem__(self, name: str) -> Any:
            refuse('a problem')
            return super().__getitem__(name)

        def get(self, name: str, default: Any = None) -> Any:
            refuse('a problem')
            return super().get(name, default)

    cache = bot.cf_cache.problem_cache
    cache.problem_by_name = Problems(cache.problem_by_name)
    get_contest = bot.cf_cache.contest_cache.get_contest

    def contest(contest_id: int) -> Any:
        refuse('a contest')
        return get_contest(contest_id)

    bot.cf_cache.contest_cache.get_contest = contest
    return writes


@pytest.mark.usefixtures('no_start_delay')
@pytest.mark.parametrize(
    'flow',
    [
        'accept',
        'decline',
        'withdraw',
        'complete',
        'offer a draw',
        'accept a draw',
        'invalidate',
        '_invalidate',
    ],
)
async def test_no_flow_looks_anything_up_after_it_writes(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    flow: str,
    request: pytest.FixtureRequest,
) -> None:
    long_ago = time.time() - 3600
    if flow in ('accept', 'decline'):
        await add_duel(user_db, problem, BOB, ALICE, Duel.PENDING)
    elif flow == 'withdraw':
        await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    else:
        start = long_ago if 'draw' in flow else None
        duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=start)
        if flow == 'accept a draw':
            await user_db.duels.offer_draw(duelid, BOB)
    status.side_effect = lambda handle: (
        [solved(make_submission, problem, int(time.time()) + 60)]
        if handle == 'alice'
        else []
    )
    writes = request.getfixturevalue('lookups_after_writes_fail')
    ctx = make_context(bot, members[ALICE], [], slash=False)
    command = {
        'offer a draw': 'draw',
        'accept a draw': 'draw',
    }.get(flow, flow)

    if flow == '_invalidate':
        await type(cog)._invalidate.callback(cog, ctx, members[ALICE])
    else:
        await getattr(type(cog), command).callback(cog, ctx)

    assert len(writes) == 1
    ctx.send.assert_awaited()


# After a restart


async def test_a_challenge_that_expired_while_the_bot_was_down_blocks_nobody(
    bot: DuelBot, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    await user_db.database.execute(
        'UPDATE duel SET expires_at = ? WHERE id = ?', (time.time() - 1, duelid)
    )

    restarted = Dueling(bot)
    await restarted.cog_load()
    try:
        assert await status_of(user_db, duelid) is Duel.EXPIRED
        assert await user_db.duels.check_duel_challenge(ALICE) is None
        assert await user_db.duels.check_duel_challenge(BOB) is None
    finally:
        await restarted.cog_unload()


@pytest.mark.usefixtures('no_start_delay')
@pytest.mark.parametrize('command', ['accept', 'decline', 'withdraw'])
async def test_a_challenge_still_in_time_after_a_restart_still_works(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    command: str,
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    restarted = Dueling(bot)
    await restarted.cog_load()
    try:
        assert await status_of(user_db, duelid) is Duel.PENDING
        assert duelid in restarted._expiries
        member = members[ALICE] if command == 'withdraw' else members[BOB]

        await getattr(type(restarted), command).callback(restarted, make_ctx(member))

        after = {
            'accept': Duel.ONGOING,
            'decline': Duel.DECLINED,
            'withdraw': Duel.WITHDRAWN,
        }[command]
        assert await status_of(user_db, duelid) is after
        assert duelid not in restarted._expiries
    finally:
        await restarted.cog_unload()


async def test_a_challenge_timed_after_a_restart_expires_on_time(
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    restarted = Dueling(bot)
    await restarted.cog_load()
    try:
        timer = restarted._expiries[duelid].task
        # Time passes: the timer wakes past the challenge's expiry.
        later = time.time() + 2 * duel.DUEL_EXPIRY_TIME
        monkeypatch.setattr(duel, 'time', SimpleNamespace(time=lambda: later))
        await timer
        assert await status_of(user_db, duelid) is Duel.EXPIRED
        assert duelid not in restarted._expiries
    finally:
        await restarted.cog_unload()


async def test_a_timer_announces_an_expiry_once(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    text = f'<@{ALICE}>, your request to duel <@{BOB}> has expired!'

    cog._time_expiry(duelid, time.time(), (channel, text))
    await cog._expiries[duelid].task
    # A second timer finds it expired already, and says nothing.
    cog._time_expiry(duelid, time.time(), (channel, text))
    await cog._expiries[duelid].task

    assert await status_of(user_db, duelid) is Duel.EXPIRED
    channel.send.assert_awaited_once()
    assert channel.send.await_args.kwargs['embed'].description == text


async def test_a_draw_offered_before_a_restart_is_still_there(
    bot: DuelBot, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    duelid = await add_duel(
        user_db, problem, ALICE, BOB, Duel.ONGOING, start=time.time() - 3600
    )
    before = Dueling(bot)
    await type(before).draw.callback(before, make_ctx(members[ALICE]))

    after = Dueling(bot)
    ctx = make_ctx(members[BOB])
    await type(after).draw.callback(after, ctx)

    assert texts(ctx) == [f'<@{BOB}> accepted draw offer by <@{ALICE}>.']
    row = await user_db.database.fetchone(
        'SELECT status, winner FROM duel WHERE id = ?', (duelid,)
    )
    assert (row.status, row.winner) == (Duel.COMPLETE, Winner.DRAW)


async def test_without_a_database_the_cog_loads_and_times_nothing(
    bot: DuelBot,
) -> None:
    bot.user_db = DummyUserDbConn()
    cog = Dueling(bot)
    await cog.cog_load()
    assert cog._expiries == {}


async def test_unloading_stops_the_timers(
    cog: Dueling, user_db: UserDbConn, problem: cf.Problem, members: dict[int, Any]
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    cog._time_expiry(duelid, time.time() + 60, None)
    timer = cog._expiries[duelid].task

    await cog.cog_unload()

    assert cog._expiries == {}
    with pytest.raises(asyncio.CancelledError):
        await timer
    assert await status_of(user_db, duelid) is Duel.PENDING


# A change saved, then a failure: the challenge still expires


async def test_a_challenge_whose_message_fails_still_expires(
    cog: Dueling,
    user_db: UserDbConn,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
) -> None:
    offer(2500)
    ctx = make_ctx(members[ALICE])
    ctx.send.side_effect = discord.HTTPException(MagicMock(status=500), 'down')

    with pytest.raises(discord.HTTPException):
        await challenge_bob(cog, ctx, '2500')

    [(duelid, _)] = [tuple(row) for row in await user_db.duels.get_pending_duels()]
    assert duelid in cog._expiries


@pytest.mark.usefixtures('no_start_delay')
async def test_an_accept_that_fails_before_the_start_times_it_again(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    cog._time_expiry(duelid, time.time() + 60, None)
    ctx = make_ctx(members[BOB])
    ctx.send.side_effect = discord.HTTPException(MagicMock(status=500), 'down')

    with pytest.raises(discord.HTTPException):
        await type(cog).accept.callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.PENDING
    assert not cog._expiries[duelid].task.done()


@pytest.mark.usefixtures('no_start_delay')
@pytest.mark.parametrize('how', ['expired', 'accepted', 'withdrawn meanwhile'])
async def test_an_accept_of_a_challenge_no_longer_pending_says_nothing_of_a_start(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    if how == 'expired':
        await user_db.duels.cancel_duel(duelid, Duel.EXPIRED)
    elif how == 'accepted':
        await user_db.duels.start_duel(duelid, time.time())
    else:
        start_duel = user_db.duels.start_duel

        async def withdrawn_first(*args: Any) -> int:
            await user_db.duels.cancel_duel(duelid, Duel.WITHDRAWN)
            return int(await start_duel(*args))

        monkeypatch.setattr(user_db.duels, 'start_duel', withdrawn_first)
    view = DuelChallengeView(
        cog, duelid, ALICE, BOB, problem, expires_at=time.time() + 60, timeout=60
    )
    interaction = press_by(bot, members[BOB])

    await view.accept_button.callback(interaction)

    said = [
        call.args[0] if call.args else call.kwargs['embed'].description
        for call in interaction.channel.send.await_args_list
    ]
    refusal = 'This challenge was already accepted, declined, withdrawn or expired.'
    if how == 'withdrawn meanwhile':
        assert said[-1] == refusal
    else:
        assert said == [refusal]
    assert duelid not in cog._expiries


async def test_complete_wont_guess_between_handles_linked_elsewhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
) -> None:
    # Xavier linked one account in one server, another in a third.
    await user_db.handles.set_handle(XAVIER, OTHER_GUILD_ID + 1, 'xavier_alt')
    duelid = await add_duel(user_db, problem, ALICE, XAVIER, Duel.ONGOING)
    ctx = make_context(bot, members[ALICE], [], slash=False)

    with pytest.raises(DuelCogError, match=f'^member {XAVIER} has no Codeforces'):
        await type(cog).complete.callback(cog, ctx)

    status.assert_not_awaited()
    assert await status_of(user_db, duelid) is Duel.ONGOING


def test_a_duel_s_problem_is_the_one_of_its_contest_among_those_of_one_name() -> None:
    # Problems of one name in different contests are different problems.
    first = cf.Problem(1, None, 'A', 'Game', 'PROGRAMMING', None, 1500, [])
    second = cf.Problem(2, None, 'B', 'Game', 'PROGRAMMING', None, 2100, [])
    bot = SimpleNamespace(
        cf_cache=SimpleNamespace(
            problem_cache=FakeProblemCache(
                problem_by_name={'Game': first},
                problem_by_key={(1, 'A'): first, (2, 'B'): second},
            )
        )
    )

    assert duel._duel_problem(bot, 'Game', 2, 'B') is second
    # Gone from the cache: what the duel stored, without a rating.
    assert duel._duel_problem(bot, 'Lost', 5, 'C') == cf.Problem(
        5, None, 'C', 'Lost', 'PROGRAMMING', None, None, []
    )


# A duel is judged as it was given: in its server, with its handles, by
# solves sent once it began.

THERE = 'Far *Club*'  # the name of OTHER_GUILD_ID, where some duels are given


def run_in(bot: DuelBot, situation: str, left: int = ALICE) -> None:
    """The bot is in both servers and works in both, unless ``situation``
    says it left OTHER_GUILD_ID or ALLOWED_GUILD_IDS leaves it out; everyone
    is a member of both, unless ``left`` left OTHER_GUILD_ID.
    """
    everyone = {user_id: object() for user_id in NAMES}

    def member(user_id: int) -> object | None:
        return None if situation == 'member left' and user_id == left else object()

    async def fetch_member(user_id: int) -> object:
        # Discord, asked about a member the bot hasn't loaded.
        found = member(user_id)
        if found is None:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason='Not Found'), 'Unknown Member'
            )
        return found

    there = SimpleNamespace(name=THERE, get_member=member, fetch_member=fetch_member)
    here = SimpleNamespace(name='Club', get_member=everyone.get)
    guilds = {GUILD_ID: here, OTHER_GUILD_ID: there}
    if situation == 'left':
        del guilds[OTHER_GUILD_ID]
    bot.get_guild = guilds.get  # type: ignore[method-assign]
    if situation == 'unlisted':
        bot.access.allowed_guilds = frozenset({GUILD_ID})


async def given_duel(
    user_db: UserDbConn,
    problem: cf.Problem,
    challenger: int,
    challengee: int,
    status: Duel,
    *,
    guild_id: int,
    handles: tuple[str, str] = ('alice', 'bob'),
    start: float | None = None,
) -> int:
    """A duel given in ``guild_id`` with ``handles``: pending, or ongoing
    since ``start``.
    """
    duelid = await user_db.duels.create_duel(
        challenger,
        challengee,
        time.time(),
        problem,
        DuelType.OFFICIAL,
        guild_id=guild_id,
        challenger_handle=handles[0],
        challengee_handle=handles[1],
    )
    if status is Duel.ONGOING:
        await user_db.duels.start_duel(duelid, time.time() if start is None else start)
    return duelid


@pytest.mark.parametrize(
    ('flow', 'what'),
    [
        ('complete', 'Your duel'),
        ('draw', 'Your duel'),
        ('invalidate', 'Your duel'),
        ('_invalidate', f"<@{ALICE}>'s duel"),
        ('accept', 'This challenge'),
    ],
)
async def test_a_duel_is_refused_in_another_server_and_names_its_own(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    flow: str,
    what: str,
) -> None:
    run_in(bot, 'works')
    if flow == 'accept':
        duelid = await given_duel(
            user_db, problem, BOB, ALICE, Duel.PENDING, guild_id=OTHER_GUILD_ID
        )
        before = Duel.PENDING
    else:
        duelid = await given_duel(
            user_db,
            problem,
            ALICE,
            BOB,
            Duel.ONGOING,
            guild_id=OTHER_GUILD_ID,
            start=time.time() - 3600 if flow == 'draw' else None,
        )
        before = Duel.ONGOING
    ctx = make_context(bot, members[ALICE], [], slash=False)

    with pytest.raises(DuelCogError) as refused:
        if flow == '_invalidate':
            await type(cog)._invalidate.callback(cog, ctx, members[ALICE])
        else:
            await getattr(type(cog), flow).callback(cog, ctx)

    assert str(refused.value) == (
        f'{what} was given in **Far \\*Club\\***. Use the command there.'
    )
    status.assert_not_awaited()
    assert await status_of(user_db, duelid) is before
    row = await user_db.database.fetchone(
        'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None and row[0] is None
    send = ctx.send
    assert isinstance(send, AsyncMock)
    send.assert_not_awaited()


@pytest.mark.parametrize(
    ('flow', 'author', 'ended'),
    [('decline', ALICE, Duel.DECLINED), ('withdraw', BOB, Duel.WITHDRAWN)],
)
async def test_a_challenge_can_be_declined_or_withdrawn_anywhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    flow: str,
    author: int,
    ended: Duel,
) -> None:
    run_in(bot, 'works')
    duelid = await given_duel(
        user_db, problem, BOB, ALICE, Duel.PENDING, guild_id=OTHER_GUILD_ID
    )
    ctx = make_context(bot, members[author], [], slash=False)

    await getattr(type(cog), flow).callback(cog, ctx)

    assert await status_of(user_db, duelid) is ended


@pytest.mark.parametrize('situation', ['left', 'unlisted', 'member left', 'here'])
async def test_a_duel_is_judged_with_the_handles_it_was_given_with(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    situation: str,
) -> None:
    # Ended where it was given, or anywhere once the bot no longer works
    # there; always with the handles it was given with, not those linked now.
    run_in(bot, 'works' if situation == 'here' else situation)
    duelid = await given_duel(
        user_db,
        problem,
        ALICE,
        BOB,
        Duel.ONGOING,
        guild_id=GUILD_ID if situation == 'here' else OTHER_GUILD_ID,
        handles=('Al', 'Bo'),
        start=10_000,
    )
    status.side_effect = lambda handle: (
        [solved(make_submission, problem, 10_100)] if handle in ('Al', 'alice') else []
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    assert [call.kwargs['handle'] for call in status.await_args_list] == ['Al', 'Bo']
    assert await status_of(user_db, duelid) is Duel.COMPLETE
    row = await user_db.database.fetchone(
        'SELECT winner FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None and row[0] == Winner.CHALLENGER


async def test_a_duel_kept_handles_needs_none_linked_where_it_ends(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
) -> None:
    # Alice challenged Xavier in OTHER_GUILD_ID and left it. Here, Xavier has
    # no handle linked, and two elsewhere.
    await user_db.handles.set_handle(XAVIER, OTHER_GUILD_ID + 1, 'xavier_alt')
    run_in(bot, 'member left')
    duelid = await given_duel(
        user_db,
        problem,
        ALICE,
        XAVIER,
        Duel.ONGOING,
        guild_id=OTHER_GUILD_ID,
        handles=('Al', 'Xa'),
        start=10_000,
    )
    status.side_effect = lambda handle: (
        [solved(make_submission, problem, 10_100)] if handle == 'Al' else []
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    assert [call.kwargs['handle'] for call in status.await_args_list] == ['Al', 'Xa']
    assert await status_of(user_db, duelid) is Duel.COMPLETE


@pytest.mark.parametrize('kept', [True, False], ids=['kept', 'older'])
async def test_only_what_was_sent_once_the_duel_began_counts(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    kept: bool,
) -> None:
    # Alice solved it before, and has a submission from before still being
    # judged; Bob solved it during the duel. Bob wins.
    if kept:
        duelid = await given_duel(
            user_db, problem, ALICE, BOB, Duel.ONGOING, guild_id=GUILD_ID, start=10_000
        )
    else:
        duelid = await add_duel(
            user_db, problem, ALICE, BOB, Duel.ONGOING, start=10_000
        )
    earlier = [
        solved(make_submission, problem, 9_000),
        make_submission(problem=problem, verdict='TESTING', creationTimeSeconds=9_999),
    ]
    status.side_effect = lambda handle: (
        earlier if handle == 'alice' else [solved(make_submission, problem, 10_000)]
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    row = await user_db.database.fetchone(
        'SELECT status, winner, finish_time FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None
    assert (Duel(row[0]), row[1], row[2]) == (Duel.COMPLETE, Winner.CHALLENGEE, 10_000)


@pytest.mark.parametrize(
    ('alice_at', 'bob_at', 'winner', 'text'),
    [
        (
            120,
            60,
            Winner.CHALLENGEE,
            f'Both <@{ALICE}> and <@{BOB}> solved it but <@{BOB}> was'
            f' {cf_common.pretty_time_format(60, always_seconds=True)} faster!',
        ),
        (
            60,
            60,
            Winner.DRAW,
            f'<@{ALICE}> and <@{BOB}> solved the problem in the exact same amount'
            " of time! It's a draw!",
        ),
        (None, 60, Winner.CHALLENGEE, f'<@{BOB}> beat <@{ALICE}> in a duel!'),
    ],
    ids=['both solved', 'same second', 'challengee alone'],
)
async def test_complete_names_the_result_and_rates_it(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    alice_at: int | None,
    bob_at: int,
    winner: Winner,
    text: str,
) -> None:
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=10_000)
    times = {'alice': alice_at, 'bob': bob_at}
    status.side_effect = lambda handle: (
        []
        if times[handle] is None
        else [solved(make_submission, problem, 10_000 + times[handle])]
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    [call] = ctx.send.await_args_list
    assert call.args[0] == text
    row = await user_db.database.fetchone(
        'SELECT status, winner, finish_time FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None
    assert (Duel(row[0]), row[1], row[2]) == (Duel.COMPLETE, winner, 10_060)
    alice = await user_db.duels.get_duel_rating(ALICE)
    bob = await user_db.duels.get_duel_rating(BOB)
    if winner is Winner.DRAW:
        assert alice == bob == 1500  # an even draw moves neither
    else:
        assert bob > 1500 > alice  # the challengee won


async def test_complete_waits_for_a_submission_being_judged(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
) -> None:
    # Even though Bob solved it: Alice's submission may have been first.
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=10_000)
    status.side_effect = lambda handle: (
        [
            make_submission(
                problem=problem, verdict='TESTING', creationTimeSeconds=10_030
            )
        ]
        if handle == 'alice'
        else [solved(make_submission, problem, 10_060)]
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(
        f'Wait a bit, <@{ALICE}>. A submission is still being judged.'
    )
    assert await status_of(user_db, duelid) is Duel.ONGOING


async def test_a_draw_can_t_be_offered_at_first(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 50_000.0
    monkeypatch.setattr(duel.time, 'time', lambda: now)
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.ONGOING, start=now - 60)
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).draw.callback(cog, ctx)

    left = cf_common.pretty_time_format(duel._DUEL_NO_DRAW_TIME - 60)
    ctx.send.assert_awaited_once_with(
        f'Think more <@{ALICE}>. You can offer a draw in {left}.'
    )
    offered = await user_db.database.fetchone(
        'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
    )
    assert offered is not None and offered[0] is None


async def test_an_index_kept_as_a_number_still_matches(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    make_problem: Any,
    make_submission: Any,
) -> None:
    # Its column holds numbers, so the index 1 comes back as one.
    numbered = make_problem(contestId=1, index='1', name='Numbered')
    duelid = await given_duel(
        user_db, numbered, ALICE, BOB, Duel.ONGOING, guild_id=GUILD_ID, start=10_000
    )
    status.side_effect = lambda handle: (
        [solved(make_submission, numbered, 10_100)] if handle == 'alice' else []
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.COMPLETE


@pytest.mark.parametrize(
    ('contest_id', 'index', 'counts'),
    [(1, 'A', True), (2, 'A', False), (1, 'B', False)],
    ids=['its problem', 'another contest', 'another index'],
)
async def test_only_its_problem_wins_not_one_of_the_same_name(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    members: dict[int, Any],
    status: AsyncMock,
    make_problem: Any,
    make_submission: Any,
    contest_id: int,
    index: str,
    counts: bool,
) -> None:
    # The same problem in the other division's contest has its name.
    given = make_problem(contestId=1, index='A', name='Twin')
    twin = make_problem(contestId=contest_id, index=index, name='Twin')
    duelid = await given_duel(
        user_db, given, ALICE, BOB, Duel.ONGOING, guild_id=GUILD_ID, start=10_000
    )
    status.side_effect = lambda handle: (
        [solved(make_submission, twin, 10_100)] if handle == 'alice' else []
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    if counts:
        assert await status_of(user_db, duelid) is Duel.COMPLETE
    else:
        assert await status_of(user_db, duelid) is Duel.ONGOING
        send = ctx.send
        assert isinstance(send, AsyncMock)
        send.assert_awaited_once_with('Nobody solved the problem yet.')


async def test_a_duelist_renamed_on_codeforces_is_judged_under_the_new_handle(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    make_submission: Any,
    make_user: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    duelid = await given_duel(
        user_db,
        problem,
        ALICE,
        BOB,
        Duel.ONGOING,
        guild_id=GUILD_ID,
        handles=('Al', 'Bo'),
        start=10_000,
    )

    async def answer(*, handle: str) -> list[cf.Submission]:
        if handle == 'Al':
            raise cf.HandleNotFoundError('handle: not found', handle)
        return [solved(make_submission, problem, 10_100)] if handle == 'Al2' else []

    async def resolve_redirects(
        handles: list[str], skip_filter: bool = False
    ) -> dict[str, Any]:
        return {'Al': make_user(handle='Al2')}

    status.side_effect = answer
    monkeypatch.setattr(cf, 'resolve_redirects', resolve_redirects)
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog).complete.callback(cog, ctx)

    assert [call.kwargs['handle'] for call in status.await_args_list] == [
        'Al',
        'Al2',
        'Bo',
    ]
    row = await user_db.database.fetchone(
        'SELECT winner FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None and row[0] == Winner.CHALLENGER


@pytest.mark.parametrize('situation', ['left', 'unlisted', 'member left'])
@pytest.mark.parametrize('opponent', [BOB, XAVIER], ids=['linked here', 'not here'])
async def test_elsewhere_staff_invalidate_only_duels_of_members_linked_there(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    situation: str,
    opponent: int,
) -> None:
    # Alice left, not Carol, the moderator.
    run_in(bot, situation)
    duelid = await given_duel(
        user_db, problem, ALICE, opponent, Duel.ONGOING, guild_id=OTHER_GUILD_ID
    )
    ctx = make_context(bot, members[CAROL], [], slash=False)

    if opponent == BOB:
        await type(cog)._invalidate.callback(cog, ctx, members[ALICE])
        assert await status_of(user_db, duelid) is Duel.INVALID
    else:
        with pytest.raises(DuelCogError, match='no Codeforces handle linked in this'):
            await type(cog)._invalidate.callback(cog, ctx, members[ALICE])
        assert await status_of(user_db, duelid) is Duel.ONGOING


async def test_a_moderator_who_left_it_does_not_make_a_duel_invalidatable_elsewhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
) -> None:
    run_in(bot, 'member left', left=CAROL)
    duelid = await given_duel(
        user_db, problem, ALICE, BOB, Duel.ONGOING, guild_id=OTHER_GUILD_ID
    )
    ctx = make_context(bot, members[CAROL], [], slash=False)

    with pytest.raises(DuelCogError, match='was given in'):
        await type(cog)._invalidate.callback(cog, ctx, members[ALICE])

    assert await status_of(user_db, duelid) is Duel.ONGOING


@pytest.mark.parametrize('situation', ['left', 'unlisted', 'member left'])
@pytest.mark.parametrize('flow', ['accept', 'draw', 'invalidate'])
async def test_a_duelist_who_cannot_act_there_acts_anywhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
    situation: str,
    flow: str,
) -> None:
    # Alice acts here: as challengee for accept, as duelist otherwise. Only
    # she left OTHER_GUILD_ID, where her opponent is still a member.
    run_in(bot, situation)
    monkeypatch.setattr(duel, '_DUEL_START_DELAY', 0)
    if flow == 'accept':
        duelid = await given_duel(
            user_db, problem, BOB, ALICE, Duel.PENDING, guild_id=OTHER_GUILD_ID
        )
    else:
        duelid = await given_duel(
            user_db,
            problem,
            ALICE,
            BOB,
            Duel.ONGOING,
            guild_id=OTHER_GUILD_ID,
            start=time.time() - 3600 if flow == 'draw' else None,
        )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await getattr(type(cog), flow).callback(cog, ctx)

    if flow == 'accept':
        assert await status_of(user_db, duelid) is Duel.ONGOING
    elif flow == 'draw':
        row = await user_db.database.fetchone(
            'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
        )
        assert row is not None and row[0] == ALICE
    else:
        assert await status_of(user_db, duelid) is Duel.INVALID


@pytest.mark.parametrize('flow', ['complete', 'draw', 'invalidate'])
async def test_a_challenger_who_left_does_not_let_the_challengee_act_elsewhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    flow: str,
) -> None:
    # Alice challenged Bob in OTHER_GUILD_ID and left it; Bob didn't, so he
    # still acts there.
    run_in(bot, 'member left', left=ALICE)
    duelid = await given_duel(
        user_db,
        problem,
        ALICE,
        BOB,
        Duel.ONGOING,
        guild_id=OTHER_GUILD_ID,
        start=time.time() - 3600 if flow == 'draw' else None,
    )
    ctx = make_context(bot, members[BOB], [], slash=False)

    with pytest.raises(DuelCogError, match='was given in'):
        await getattr(type(cog), flow).callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.ONGOING
    row = await user_db.database.fetchone(
        'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
    )
    assert row is not None and row[0] is None


@pytest.mark.parametrize('flow', ['draw', 'invalidate'])
async def test_a_challengee_who_left_acts_anywhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    flow: str,
) -> None:
    # Bob, challenged by Alice in OTHER_GUILD_ID, left it; Alice didn't.
    run_in(bot, 'member left', left=BOB)
    duelid = await given_duel(
        user_db,
        problem,
        ALICE,
        BOB,
        Duel.ONGOING,
        guild_id=OTHER_GUILD_ID,
        start=time.time() - 3600 if flow == 'draw' else None,
    )
    ctx = make_context(bot, members[BOB], [], slash=False)

    await getattr(type(cog), flow).callback(cog, ctx)

    if flow == 'draw':
        row = await user_db.database.fetchone(
            'SELECT draw_offered_by FROM duel WHERE id = ?', (duelid,)
        )
        assert row is not None and row[0] == BOB
    else:
        assert await status_of(user_db, duelid) is Duel.INVALID


async def test_a_challenger_who_left_does_not_let_the_challengee_accept_elsewhere(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
) -> None:
    # Bob challenged Alice in OTHER_GUILD_ID and left it; Alice didn't.
    run_in(bot, 'member left', left=BOB)
    duelid = await given_duel(
        user_db, problem, BOB, ALICE, Duel.PENDING, guild_id=OTHER_GUILD_ID
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    with pytest.raises(DuelCogError, match='was given in'):
        await type(cog).accept.callback(cog, ctx)

    assert await status_of(user_db, duelid) is Duel.PENDING


async def test_staff_of_the_server_a_duel_was_given_in_invalidate_it(
    cog: Dueling,
    bot: DuelBot,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
) -> None:
    # Here, Xavier needs no handle linked: the duel was given here.
    run_in(bot, 'works')
    duelid = await given_duel(
        user_db, problem, ALICE, XAVIER, Duel.ONGOING, guild_id=GUILD_ID
    )
    ctx = make_context(bot, members[ALICE], [], slash=False)

    await type(cog)._invalidate.callback(cog, ctx, members[ALICE])

    assert await status_of(user_db, duelid) is Duel.INVALID


# A challenge that wasn't accepted holds its challenger back from the same member


async def end_unaccepted(
    bot: DuelBot,
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    how: str,
) -> None:
    """Have Alice's challenge to Bob end without being accepted, ``how``."""
    if how in ('decline_button', 'withdraw_button'):
        member = members[BOB] if how == 'decline_button' else members[ALICE]
        await press(bot, user_db, problem, how, member)
        return
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    if how in ('decline', 'withdraw'):
        member = members[BOB] if how == 'decline' else members[ALICE]
        await getattr(type(cog), how).callback(cog, make_ctx(member))
    elif how == 'expired':
        cog._time_expiry(duelid, time.time(), None)
        await cog._expiries[duelid].task
    else:  # expired 5 minutes before the bot came back
        await user_db.database.execute(
            'UPDATE duel SET expires_at = ? WHERE id = ?', (time.time() - 300, duelid)
        )
        restarted = Dueling(bot)
        await restarted.cog_load()
        await restarted.cog_unload()


UNACCEPTED = [
    'decline',
    'withdraw',
    'decline_button',
    'withdraw_button',
    'expired',
    'expired while down',
]


@pytest.mark.parametrize('how', UNACCEPTED)
async def test_a_challenger_waits_to_challenge_the_same_member_again(
    bot: DuelBot,
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    resolve_handles: AsyncMock,
    how: str,
) -> None:
    # Challenge, withdraw and challenge again pinged Bob every 20 seconds.
    await end_unaccepted(bot, cog, user_db, problem, members, how)
    ctx = make_ctx(members[ALICE])

    with pytest.raises(DuelCogError) as refused:
        await challenge_bob(cog, ctx)

    # By name: the refusal pings nobody. Codeforces isn't asked, so the
    # challenge's cooldown is given back. A challenge that expired while the
    # bot was down ended when its time ran out.
    left = '5 minutes' if how == 'expired while down' else '10 minutes'
    assert str(refused.value) == f'You can challenge bob again in {left}.'
    status.assert_not_awaited()
    ctx.send.assert_not_awaited()
    assert await user_db.duels.check_duel_challenge(ALICE) is None
    ctx.command.reset_cooldown.assert_called_once_with(ctx)


async def test_the_wait_names_the_member_as_text(
    bot: DuelBot,
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    resolve_handles: AsyncMock,
) -> None:
    await end_unaccepted(bot, cog, user_db, problem, members, 'withdraw')
    members[BOB].display_name = '*bob*'

    with pytest.raises(DuelCogError) as refused:
        await challenge_bob(cog, make_ctx(members[ALICE]))

    assert str(refused.value) == (r'You can challenge \*bob\* again in 10 minutes.')


@pytest.mark.parametrize(
    ('ago', 'shown'),
    [
        (0, '10 minutes'),
        (61, '9 minutes'),  # 8 minutes 59 seconds, rounded up
        (100, '9 minutes'),  # 8 minutes 20 seconds: up, not to the nearest
        (540, '1 minute'),
        (570, '30 seconds'),
        (599.5, '1 second'),
    ],
)
async def test_the_wait_left_is_rounded_up(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    status: AsyncMock,
    resolve_handles: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    ago: float,
    shown: str,
) -> None:
    now = time.time()
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    await user_db.duels.cancel_duel(duelid, Duel.WITHDRAWN, now - ago)
    monkeypatch.setattr(duel, 'time', SimpleNamespace(time=lambda: now))

    with pytest.raises(DuelCogError) as refused:
        await challenge_bob(cog, make_ctx(members[ALICE]))

    assert str(refused.value) == f'You can challenge bob again in {shown}.'


async def test_after_the_wait_the_same_member_can_be_challenged(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
) -> None:
    offer(2500)
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    await user_db.duels.cancel_duel(
        duelid, Duel.WITHDRAWN, time.time() - duel._RECHALLENGE_WAIT - 1
    )

    await challenge_bob(cog, make_ctx(members[ALICE]), '2500')

    assert await user_db.duels.check_duel_withdraw(ALICE) is not None


async def test_the_wait_holds_back_only_the_challenger_from_that_member(
    bot: DuelBot,
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    offer: Callable[..., CountingProblemCache],
) -> None:
    offer(2500)
    await end_unaccepted(bot, cog, user_db, problem, members, 'decline')

    # Alice can challenge another member...
    carol = members[CAROL]
    await type(cog).challenge.callback(cog, make_ctx(members[ALICE]), carol, '2500')
    # ...and Bob, who declined, can challenge Alice once she is free.
    await type(cog).withdraw.callback(cog, make_ctx(members[ALICE]))
    await type(cog).challenge.callback(
        cog, make_ctx(members[BOB]), members[ALICE], '2500'
    )

    challenge = await user_db.duels.check_duel_withdraw(BOB)
    assert challenge is not None
    assert int(challenge.challengee) == ALICE


async def test_a_challenge_s_timer_counts_as_background_work(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The timer that duel challenge starts outlives it.
    duelid = await add_duel(user_db, problem, ALICE, BOB, Duel.PENDING)
    counted: list[bool] = []
    cancel = user_db.duels.cancel_duel

    async def cancel_duel(*args: Any) -> int:
        counted.append(cf._from_a_command())
        return await cancel(*args)

    monkeypatch.setattr(user_db.duels, 'cancel_duel', cancel_duel)

    async def command() -> None:
        cf.calls_from_command()
        cog._time_expiry(duelid, time.time(), None)
        # Still running: the timer would count as the command's otherwise.
        await cog._expiries[duelid].task

    await asyncio.create_task(command())

    assert counted == [False]


# duel rating: drawn off the event loop


async def test_duel_rating_plots_each_member_s_ratings_named_in_the_legend(
    cog: Dueling,
    user_db: UserDbConn,
    problem: cf.Problem,
    members: dict[int, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # alice beats bob twice.
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=10)
    await add_duel(user_db, problem, ALICE, BOB, Duel.COMPLETE, start=20)
    first = round(duel.elo_delta(1500, 1500, 1))
    second = round(duel.elo_delta(1500 + first, 1500 - first, 1))
    drawn: list[tuple[list[list[float]], list[str], str]] = []
    render = gc.render

    def rendered(
        draw: gc.Draw, figsize: tuple[float, float] | None = None
    ) -> discord.File:
        def recorded(fig: Figure, ax: Axes) -> None:
            draw(fig, ax)
            legend = ax.get_legend()
            drawn.append(
                (
                    # The members' lines, then the rank bands' grid lines.
                    [[float(y) for y in line.get_ydata()] for line in ax.lines[:2]],
                    [text.get_text() for text in legend.get_texts()],
                    threading.current_thread().name,
                )
            )

        return render(recorded, figsize)

    monkeypatch.setattr(gc, 'render', rendered)
    ctx = make_ctx(members[ALICE])

    await type(cog).rating.callback(cog, ctx, members[ALICE], members[BOB])

    ((lines, legend, thread),) = drawn
    assert lines == [
        [1500 + first, 1500 + first + second],
        [1500 - first, 1500 - first - second],
    ]
    assert legend == [
        f'alice ({1500 + first + second})',
        f'bob ({1500 - first - second})',
    ]
    # In the one plot thread, one plot at a time.
    assert thread.startswith('plot')
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args is not None
    embed = ctx.send.await_args.kwargs['embed']
    assert embed.title == 'Duel rating graph'
    assert embed.image.url == 'attachment://plot.png'
