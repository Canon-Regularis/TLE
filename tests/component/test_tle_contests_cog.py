"""Tests for TLE's Contests cog (tle.cogs.contests): the contest list and
ranklists. The Reminders cog's tests are in test_reminders_cog.py, and the
RatedVc cog's in test_rated_vc_cog.py.

Commands run by calling their callbacks, as discord.py does once it has parsed
the arguments, with a real in-memory user database (the ``user_db`` fixture).
Discord itself (contexts, the server, its channels and members) is mocked.
"""

from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import discord
import pytest
from discord.ext import commands

from tests.component.contests_common import (
    BOT_CHANNEL_ID,
    BOT_POSITION,
    BOT_ROLE_ID,
    CONTEST_ID,
    CONTEST_NAME,
    EVERYONE,
    GUILD_ID,
    PINGS_ROLE_ID,
    WAIT_TEXT,
    coming_contest,
    contest_cache,
    data_lines,
    make_change,
    make_channel,
    make_contest,
    make_ctx,
    make_member,
    make_role,
    until,
    watermelon,
)
from tle import constants
from tle.access.help import describe_cooldown
from tle.cogs import contests
from tle.cogs.contests import (
    RANKLIST_LISTED_NOTE,
    RANKLIST_OFFICIAL_NOTE,
    RANKLIST_PREDICTED_NOTE,
    Contests,
)
from tle.util import (
    codeforces_common as cf_common,
    events,
)
from tle.util.cache import ContestNotFound, RanklistNotMonitored
from tle.util.codeforces_api import (
    Contest,
    Member,
    Party,
    ProblemResult,
    RanklistRow,
    RatingChange,
)
from tle.util.db.user_db_conn import UserDbConn
from tle.util.ranklist import Ranklist
from tle.util.standings import (
    UNLISTED_NOTE,
    ContestCogError,
    cf_or_ioi_table,
    icpc_table,
    make_pages,
    standing_rows,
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
async def cog(bot: MagicMock) -> AsyncIterator[Contests]:
    cog = Contests(bot)
    yield cog
    # Its listener goes with it.
    await cog.cog_unload()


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
    }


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


def test_a_member_left_out_has_a_blank_cell_for_each_column() -> None:
    # table.Table needs every cell.
    contest = make_contest('FINISHED')
    ranklist = official_ranklist(
        contest, [make_row('tourist', 500, rank=2)], make_change('hidden', 1, 50)
    )
    hidden = [('hidden', ranklist.get_standing_row('hidden'))]

    *_, cf_body = cf_or_ioi_table(['A', 'B'], hidden, [50], mode='cf')
    *_, icpc_body = icpc_table(['A', 'B'], hidden, [50])

    assert cf_body == [[1, 'hidden:*', '', '', '', '+50']]
    assert icpc_body == [[1, 'hidden:*', '', '', '', '', '+50']]


def test_only_a_page_with_a_member_left_out_explains_the_mark() -> None:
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

    pages = make_pages(contest, ['A'], standings, [50] + [10] * 17)

    first, second = (content for content, _ in pages)
    assert UNLISTED_NOTE in first.splitlines()
    assert UNLISTED_NOTE not in second
    # Fifteen rows a page.
    assert [len(data_lines(page)) for page in (first, second)] == [15, 3]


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


def test_only_virtual_rows_are_kept_when_asked() -> None:
    contestant = make_row('alice', 5, rank=1)
    virtual = make_row('bob', 4, rank=2)
    virtual = virtual._replace(party=virtual.party._replace(participantType='VIRTUAL'))
    by_handle = {'alice': contestant, 'bob': virtual}
    ranklist = MagicMock()
    ranklist.get_standing_row.side_effect = by_handle.__getitem__

    assert standing_rows(ranklist, ['alice', 'bob'], virtual_only=True) == [
        ('bob', virtual)
    ]
    assert standing_rows(ranklist, ['alice', 'bob'], virtual_only=False) == [
        ('alice', contestant),
        ('bob', virtual),
    ]


# The contest list at start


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


async def test_each_refresh_reloads_the_lists(cog: Contests, bot: MagicMock) -> None:
    contest_cache(bot, [])
    bot.event_sys = events.EventSystem()
    await cog.cog_load()
    contest = coming_contest()
    bot.cf_cache.contest_cache.contests = [contest]

    bot.event_sys.dispatch(events.ContestListRefresh, [contest])

    await until(lambda: cog.future_contests == [contest])


def test_it_listens_to_no_discord_event(cog: Contests) -> None:
    # Reminders, planned once the bot is ready, are the Reminders cog's.
    assert cog.get_listeners() == []


async def test_unloaded_it_stops_listening(cog: Contests, bot: MagicMock) -> None:
    contest_cache(bot, [])
    bot.event_sys = events.EventSystem()
    await cog.cog_load()

    await cog.cog_unload()

    assert bot.event_sys.listeners_by_event[events.ContestListRefresh] == set()


async def test_it_loads_without_tles_caches(bot: MagicMock) -> None:
    # As in the boot tests, which leave TLE's caches out.
    del bot.cf_cache
    cog = Contests(bot)

    await cog.cog_load()

    assert cog.future_contests is None
    await cog.cog_unload()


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
