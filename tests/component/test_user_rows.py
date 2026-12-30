"""The rows the user database's repositories return (#92): each a type of its
own, built by name from a real query, so that a column renamed in a query
fails here. Every column is given a value of its own, so that a field read
from the wrong column fails too.
"""

import inspect
import typing
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tle.util import codeforces_api as cf, codeforces_common as cf_common
from tle.util.db.user import (
    access_settings,
    bot_roles,
    duels,
    gitgud,
    handles,
    rank_updates,
    rated_vcs,
    referrals,
    reminders,
    starboard,
)
from tle.util.db.user._base import Repository
from tle.util.db.user.duels import (
    ChallengeReceived,
    ChallengeSent,
    DrawableDuel,
    Duel,
    DuelType,
    DuelWin,
    Duelist,
    FinishedDuel,
    OfficialDuelResult,
    OngoingDuel,
    OngoingDuelLine,
    PendingChallenge,
    PendingExpiry,
    RecentDuel,
    Winner,
)
from tle.util.db.user.gitgud import ActiveChallenge, Gitgud, GitlogEntry, Gudgitter
from tle.util.db.user.handles import MemberAccount
from tle.util.db.user.rated_vcs import (
    RatedVC,
    RatedVcMember,
    RatedVcResult,
    RatedVcRow,
    ResultsPost,
    VcRatingPoint,
)
from tle.util.db.user.reminders import ReminderSettings
from tle.util.db.user_db_conn import UserDbConn

CHALLENGER, CHALLENGEE, OTHER = 101, 202, 999
GUILD = 303


async def insert(user_db: UserDbConn, table: str, **columns: Any) -> int:
    """A row of ``table`` written as is; its rowid."""
    names = ', '.join(columns)
    marks = ', '.join('?' * len(columns))
    result = await user_db.database.execute(
        f'INSERT INTO {table} ({names}) VALUES ({marks})', tuple(columns.values())
    )
    assert result.lastrowid is not None
    return result.lastrowid


async def insert_duel(user_db: UserDbConn, **columns: Any) -> int:
    # An id of its own: a fresh table would give 1, which a stored index of 1,
    # or True, would equal.
    columns.setdefault('id', 41)
    return await insert(
        user_db,
        'duel',
        challenger=CHALLENGER,
        challengee=CHALLENGEE,
        issue_time=900.5,
        problem_name='Two Arrays',
        contest_id=1234,
        **columns,
    )


class TestDuels:
    async def test_a_pending_challenge(self, user_db: UserDbConn) -> None:
        # An index of digits is stored as a number, and comes back as text.
        duel_id = await insert_duel(
            user_db,
            p_index='1',
            status=Duel.PENDING,
            type=DuelType.OFFICIAL,
            expires_at=1200.25,
            guild_id=GUILD,
        )

        accept = await user_db.duels.check_duel_accept(CHALLENGEE)
        assert type(accept) is PendingChallenge
        assert accept == PendingChallenge(
            id=duel_id,
            challenger=CHALLENGER,
            problem_name='Two Arrays',
            contest_id=1234,
            p_index='1',
            expires_at=1200.25,
            guild_id=GUILD,
        )
        assert type(accept.p_index) is str
        decline = await user_db.duels.check_duel_decline(CHALLENGEE)
        assert type(decline) is ChallengeReceived
        assert decline == ChallengeReceived(id=duel_id, challenger=CHALLENGER)
        withdraw = await user_db.duels.check_duel_withdraw(CHALLENGER)
        assert type(withdraw) is ChallengeSent
        assert withdraw == ChallengeSent(id=duel_id, challengee=CHALLENGEE)
        pending = await user_db.duels.get_pending_duels()
        assert [type(row) for row in pending] == [PendingExpiry]
        assert pending == [PendingExpiry(id=duel_id, expires_at=1200.25)]
        assert await user_db.duels.check_duel_challenge(CHALLENGER) == duel_id
        assert await user_db.duels.check_duel_challenge(CHALLENGEE) == duel_id

    async def test_a_challenge_from_before_migration_8_has_no_server(
        self, user_db: UserDbConn
    ) -> None:
        duel_id = await insert_duel(
            user_db, p_index='A', status=Duel.PENDING, expires_at=1200.5
        )

        accept = await user_db.duels.check_duel_accept(CHALLENGEE)
        assert accept is not None
        assert (accept.expires_at, accept.guild_id) == (1200.5, None)
        assert await user_db.duels.get_pending_duels() == [
            PendingExpiry(id=duel_id, expires_at=1200.5)
        ]

    async def test_none_when_there_is_no_challenge(self, user_db: UserDbConn) -> None:
        assert await user_db.duels.check_duel_accept(OTHER) is None
        assert await user_db.duels.check_duel_decline(OTHER) is None
        assert await user_db.duels.check_duel_withdraw(OTHER) is None
        assert await user_db.duels.check_duel_draw(OTHER) is None
        assert await user_db.duels.check_duel_complete(OTHER) is None
        assert await user_db.duels.check_duel_challenge(OTHER) is None

    async def test_an_ongoing_duel(self, user_db: UserDbConn) -> None:
        duel_id = await insert_duel(
            user_db,
            p_index='2',
            status=Duel.ONGOING,
            type=DuelType.UNOFFICIAL,
            start_time=1000.75,
            draw_offered_by=OTHER,  # not either duelist's id, so a swap shows
            guild_id=GUILD,
            challenger_handle='alice',
            challengee_handle='bob',
        )

        draw = await user_db.duels.check_duel_draw(CHALLENGER)
        assert type(draw) is DrawableDuel
        assert draw == DrawableDuel(
            id=duel_id,
            challenger=CHALLENGER,
            challengee=CHALLENGEE,
            start_time=1000.75,
            type=DuelType.UNOFFICIAL,
            draw_offered_by=OTHER,
            guild_id=GUILD,
        )
        assert type(draw.type) is DuelType
        complete = await user_db.duels.check_duel_complete(CHALLENGEE)
        assert type(complete) is OngoingDuel
        assert complete == OngoingDuel(
            id=duel_id,
            challenger=CHALLENGER,
            challengee=CHALLENGEE,
            start_time=1000.75,
            problem_name='Two Arrays',
            contest_id=1234,
            p_index='2',
            type=DuelType.UNOFFICIAL,
            guild_id=GUILD,
            challenger_handle='alice',
            challengee_handle='bob',
        )
        assert type(complete.type) is DuelType
        assert type(complete.p_index) is str
        ongoing = await user_db.duels.get_ongoing_duels()
        assert [type(row) for row in ongoing] == [OngoingDuelLine]
        assert ongoing == [
            OngoingDuelLine(
                start_time=1000.75,
                problem_name='Two Arrays',
                challenger=CHALLENGER,
                challengee=CHALLENGEE,
                contest_id=1234,
                p_index='2',
            )
        ]
        assert await user_db.duels.check_duel_challenge(CHALLENGER) == duel_id

    async def test_a_complete_duel(self, user_db: UserDbConn) -> None:
        duel_id = await insert_duel(
            user_db,
            p_index='3',
            status=Duel.COMPLETE,
            type=DuelType.OFFICIAL,
            start_time=1000.75,
            finish_time=1600.5,
            winner=Winner.CHALLENGEE,
            guild_id=GUILD,
        )
        finished = FinishedDuel(
            id=duel_id,
            start_time=1000.75,
            finish_time=1600.5,
            problem_name='Two Arrays',
            challenger=CHALLENGER,
            challengee=CHALLENGEE,
            winner=Winner.CHALLENGEE,
            contest_id=1234,
            p_index='3',
        )

        for rows in (
            await user_db.duels.get_duels(CHALLENGER),
            await user_db.duels.get_pair_duels(CHALLENGEE, CHALLENGER),
        ):
            assert [type(row) for row in rows] == [FinishedDuel]
            assert rows == [finished]
            assert type(rows[0].p_index) is str
        recent = await user_db.duels.get_recent_duels()
        assert [type(row) for row in recent] == [RecentDuel]
        assert recent == [
            RecentDuel(
                id=duel_id,
                start_time=1000.75,
                finish_time=1600.5,
                problem_name='Two Arrays',
                challenger=CHALLENGER,
                challengee=CHALLENGEE,
                winner=Winner.CHALLENGEE,
            )
        ]
        wins = await user_db.duels.get_duel_wins(CHALLENGEE)
        assert [type(row) for row in wins] == [DuelWin]
        assert wins == [
            DuelWin(
                start_time=1000.75,
                finish_time=1600.5,
                problem_name='Two Arrays',
                challenger=CHALLENGER,
                challengee=CHALLENGEE,
                contest_id=1234,
                p_index='3',
            )
        ]
        assert await user_db.duels.get_duel_wins(CHALLENGER) == []
        official = await user_db.duels.get_complete_official_duels()
        assert [type(row) for row in official] == [OfficialDuelResult]
        assert official == [
            OfficialDuelResult(
                challenger=CHALLENGER,
                challengee=CHALLENGEE,
                winner=Winner.CHALLENGEE,
                finish_time=1600.5,
            )
        ]
        assert await user_db.duels.get_duel_problem_names(CHALLENGER) == ['Two Arrays']

    async def test_the_duelists(self, user_db: UserDbConn) -> None:
        await insert(user_db, 'duelist', user_id=CHALLENGER, rating=1450)
        await insert(user_db, 'duelist', user_id=CHALLENGEE, rating=1725)

        duelists = await user_db.duels.get_duelists()
        assert [type(row) for row in duelists] == [Duelist, Duelist]
        assert duelists == [
            Duelist(user_id=CHALLENGEE, rating=1725),
            Duelist(user_id=CHALLENGER, rating=1450),
        ]
        assert await user_db.duels.is_duelist(CHALLENGER) is True
        assert await user_db.duels.is_duelist(OTHER) is False


class TestGitgud:
    async def test_an_open_challenge_then_its_log(self, user_db: UserDbConn) -> None:
        # An index of 7, as the challenge's id is 1.
        problem = SimpleNamespace(name='Two Arrays', contestId=1234, index='7')
        await user_db.gitgud.new_challenge(
            CHALLENGER, 900.5, problem, 200, guild_id=GUILD, handle='alice'
        )

        (challenge_id,) = await user_db.database.fetchone(
            'SELECT id FROM challenge WHERE user_id = ?', (CHALLENGER,)
        )
        active = await user_db.gitgud.check_challenge(CHALLENGER)
        assert type(active) is ActiveChallenge
        assert active == ActiveChallenge(
            id=challenge_id,
            issue_time=900.5,
            problem_name='Two Arrays',
            contest_id=1234,
            p_index='7',
            rating_delta=200,
            guild_id=GUILD,
            handle='alice',
        )
        assert type(active.p_index) is str
        assert await user_db.gitgud.check_challenge(OTHER) is None
        gudgitters = await user_db.gitgud.get_gudgitters()
        assert [type(row) for row in gudgitters] == [Gudgitter]
        assert gudgitters == [Gudgitter(user_id=CHALLENGER, score=0)]

        await user_db.gitgud.complete_challenge(CHALLENGER, active.id, 950.25, 17)

        assert await user_db.gitgud.get_gudgitters() == [
            Gudgitter(user_id=CHALLENGER, score=17)
        ]
        assert await user_db.gitgud.howgud(CHALLENGER) == [200]
        log = await user_db.gitgud.gitlog(CHALLENGER)
        assert [type(row) for row in log] == [GitlogEntry]
        assert log == [
            GitlogEntry(
                issue_time=900.5,
                finish_time=950.25,
                problem_name='Two Arrays',
                contest_id=1234,
                p_index='7',
                rating_delta=200,
                status=Gitgud.GOTGUD,
            )
        ]
        assert type(log[0].p_index) is str


ALICE = cf.User(
    handle='Alice',
    firstName='Ada',
    lastName='Lovelace',
    country='UK',
    city='London',
    organization='Analytical',
    contribution=7,
    rating=1801,
    maxRating=1999,
    lastOnlineTimeSeconds=111,
    registrationTimeSeconds=222,
    friendOfCount=33,
    titlePhoto='https://userpic.codeforces.org/1.jpg',
)


class TestCachedAccounts:
    async def test_an_account_is_read_field_by_field(self, user_db: UserDbConn) -> None:
        await user_db.handles.cache_cf_user(ALICE)

        user = await user_db.handles.fetch_cf_user('alice')

        assert type(user) is cf.User
        assert user._asdict() == ALICE._asdict()
        assert await user_db.handles.fetch_cf_user('nobody') is None

    async def test_a_server_s_accounts_with_one_not_cached(
        self, user_db: UserDbConn
    ) -> None:
        await user_db.handles.cache_cf_user(ALICE)
        await user_db.handles.set_handle(CHALLENGER, GUILD, 'Alice')
        await user_db.handles.set_handle(CHALLENGEE, GUILD, 'Uncached')

        users = await user_db.handles.get_cf_users_for_guild(GUILD)

        assert all(type(user) is MemberAccount for user in users)
        assert sorted(users) == [
            MemberAccount(
                user_id=CHALLENGER,
                handle='Alice',
                country='UK',
                rating=1801,
                maxRating=1999,
            ),
            # The handle alone: no country and no rating.
            MemberAccount(
                user_id=CHALLENGEE,
                handle='Uncached',
                country=None,
                rating=None,
                maxRating=None,
            ),
        ]


class TestLinkedAccount:
    """``cf_common.linked_account``: what the commands of a member's own
    handle use, as ;gitgud and ;duel challenge.
    """

    @pytest.fixture
    def info(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
        info = AsyncMock(
            return_value=[ALICE._replace(titlePhoto='//userpic.codeforces.org/1.jpg')]
        )
        monkeypatch.setattr(cf.user, 'info', info)
        return info

    async def test_a_stored_account_asks_codeforces_nothing(
        self, user_db: UserDbConn, info: AsyncMock
    ) -> None:
        await user_db.handles.cache_cf_user(ALICE)

        assert await cf_common.linked_account(user_db, 'Alice') == ALICE
        info.assert_not_awaited()

    async def test_an_account_not_stored_is_asked_for_and_stored(
        self, user_db: UserDbConn, info: AsyncMock
    ) -> None:
        # As for a link made before accounts were stored with it.
        assert await cf_common.linked_account(user_db, 'Alice') == ALICE
        info.assert_awaited_once_with(handles=['Alice'])
        assert await user_db.handles.fetch_cf_user('Alice') == ALICE

        assert await cf_common.linked_account(user_db, 'Alice') == ALICE
        info.assert_awaited_once()  # stored now


class TestRatedVcs:
    async def test_a_rated_vc_has_every_column(self, user_db: UserDbConn) -> None:
        # An id, status and results post of their own (a fresh table would
        # give id 1, as FINISHED and STARTED are), so a swap shows.
        vc_id = await insert(
            user_db,
            'rated_vcs',
            id=77,
            contest_id=1234,
            start_time=1000.5,
            finish_time=2000.25,
            status=RatedVC.FINISHED,
            guild_id=GUILD,
            results_post=ResultsPost.DONE,
            standings_message_id=404,
            results_channel_id=505,
            results_parts='[]',
        )

        vc = await user_db.rated_vcs.get_rated_vc(vc_id)

        assert type(vc) is RatedVcRow
        assert vc == RatedVcRow(
            id=vc_id,
            contest_id=1234,
            start_time=1000.5,
            finish_time=2000.25,
            status=RatedVC.FINISHED,
            guild_id=GUILD,
            results_post=ResultsPost.DONE,
            standings_message_id=404,
            results_channel_id=505,
            results_parts='[]',
        )
        assert await user_db.rated_vcs.get_rated_vc(vc_id + 1) is None

    async def test_an_ongoing_rated_vc_and_its_members(
        self, user_db: UserDbConn
    ) -> None:
        vc_id = await insert(
            user_db,
            'rated_vcs',
            contest_id=1234,
            start_time=1000.5,
            finish_time=2000.25,
            status=RatedVC.ONGOING,
            guild_id=GUILD,
        )
        await insert(
            user_db, 'rated_vc_users', vc_id=vc_id, user_id=CHALLENGER, left_at=1500.75
        )
        await insert(user_db, 'rated_vc_users', vc_id=vc_id, user_id=CHALLENGEE)

        ongoing = await user_db.rated_vcs.get_ongoing_rated_vc_of(CHALLENGER)
        assert type(ongoing) is RatedVcRow
        assert ongoing == RatedVcRow(
            id=vc_id,
            contest_id=1234,
            start_time=1000.5,
            finish_time=2000.25,
            status=RatedVC.ONGOING,
            guild_id=GUILD,
            results_post=None,
            standings_message_id=None,
            results_channel_id=None,
            results_parts=None,
        )
        assert await user_db.rated_vcs.get_ongoing_rated_vc_of(OTHER) is None
        members = await user_db.rated_vcs.get_rated_vc_members(vc_id)
        assert [type(row) for row in members] == [RatedVcMember, RatedVcMember]
        assert sorted(members) == [
            RatedVcMember(user_id=CHALLENGER, left_at=1500.75),
            RatedVcMember(user_id=CHALLENGEE, left_at=None),
        ]

    async def test_results_and_rating_history(self, user_db: UserDbConn) -> None:
        await user_db.handles.set_handle(CHALLENGER, GUILD, 'alice')
        first, second = [
            await insert(
                user_db,
                'rated_vcs',
                contest_id=1234,
                start_time=1000.5,
                finish_time=2000.25,
                status=RatedVC.FINISHED,
                guild_id=GUILD,
            )
            for _ in range(2)
        ]
        await insert(
            user_db, 'rated_vc_users', vc_id=first, user_id=CHALLENGER, rating=1612
        )
        await insert(
            user_db, 'rated_vc_users', vc_id=second, user_id=CHALLENGER, rating=1655
        )
        await insert(
            user_db, 'rated_vc_users', vc_id=second, user_id=CHALLENGEE, rating=1548
        )

        results = await user_db.rated_vcs.get_rated_vc_results(second)
        assert [type(row) for row in results] == [RatedVcResult, RatedVcResult]
        assert results == [
            RatedVcResult(
                user_id=CHALLENGER, handle='alice', new_rating=1655, old_rating=1612
            ),
            # No handle in the server, and no rating before.
            RatedVcResult(
                user_id=CHALLENGEE, handle=None, new_rating=1548, old_rating=None
            ),
        ]
        history = await user_db.rated_vcs.get_vc_rating_history(CHALLENGER)
        assert [type(row) for row in history] == [VcRatingPoint, VcRatingPoint]
        assert sorted(history) == [
            VcRatingPoint(vc_id=first, rating=1612),
            VcRatingPoint(vc_id=second, rating=1655),
        ]


class TestReminders:
    async def test_a_server_s_settings(self, user_db: UserDbConn) -> None:
        await user_db.reminders.set_reminder_settings(GUILD, 11, 22, '[10, 60]')

        settings = await user_db.reminders.get_reminder_settings(GUILD)

        assert type(settings) is ReminderSettings
        assert settings == ReminderSettings(
            channel_id=11, role_id=22, before='[10, 60]'
        )
        assert await user_db.reminders.get_reminder_settings(OTHER) is None

    async def test_a_row_kept_from_before_migration_11_has_nones(
        self, user_db: UserDbConn
    ) -> None:
        await insert(user_db, 'reminder', guild_id=GUILD)

        assert await user_db.reminders.get_reminder_settings(GUILD) == (
            ReminderSettings(channel_id=None, role_id=None, before=None)
        )


REPOSITORY_MODULES = [
    access_settings,
    bot_roles,
    duels,
    gitgud,
    handles,
    rank_updates,
    rated_vcs,
    referrals,
    reminders,
    starboard,
]


def _repository_methods() -> list[tuple[str, Any]]:
    methods = []
    for module in REPOSITORY_MODULES:
        for _, kind in inspect.getmembers(module, inspect.isclass):
            if not issubclass(kind, Repository) or kind is Repository:
                continue
            if kind.__module__ != module.__name__:
                continue  # imported, and checked in its own module
            for name, method in inspect.getmembers(kind, inspect.isfunction):
                if not name.startswith('_') and name in vars(kind):
                    methods.append((f'{kind.__name__}.{name}', method))
    return methods


def _has_any(hint: object) -> bool:
    return hint is Any or any(_has_any(arg) for arg in typing.get_args(hint))


def test_the_methods_are_found() -> None:
    names = [name for name, _ in _repository_methods()]
    assert 'DuelRepo.get_duels' in names
    assert 'ReminderRepo.get_reminder_settings' in names
    assert len(names) > 100


@pytest.mark.parametrize(('name', 'method'), _repository_methods())
def test_no_repository_method_returns_any(name: str, method: Any) -> None:
    # What a cog gets back is checked field by field (#92).
    returns = typing.get_type_hints(method)['return']
    assert not _has_any(returns), f'{name} returns {returns}'
