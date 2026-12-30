"""Component tests for tle.util.db.user_db_conn — async aiosqlite, mostly in memory."""

import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager, closing

import pytest

from tests.dbfaults import (
    InjectedFault,
    assert_no_open_transaction,
    fails_cleanly_at_every_statement,
    pause_at,
)
from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations import migrate
from tle.util.db import user_migrations
from tle.util.db.user_db_conn import (
    DUEL_EXPIRY_TIME,
    REFERRAL_WINDOW,
    DatabaseDisabledError,
    Duel,
    DuelType,
    DuelistBusyError,
    DummyUserDbConn,
    Gitgud,
    RatedVC,
    RatedVcBusyError,
    RatedVcLeave,
    Referral,
    ResultsPost,
    StatusChange,
    TooManyInactiveError,
    UniqueConstraintFailed,
    UserDbConn,
    Winner,
    namedtuple_factory,
)


class TestTableCreation:
    async def test_tables_exist(self, user_db):
        rows = await user_db.database.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        table_names = {row[0] for row in rows}
        expected = {
            'user_handle',
            'cf_user_cache',
            'duelist',
            'duel',
            'challenge',
            'user_challenge',
            'reminder',
            'rankup',
            'auto_role_update',
            'rated_vcs',
            'rated_vc_users',
            'rated_vc_settings',
            'starboard_config_v1',
            'starboard_emoji_v1',
            'starboard_message_v1',
            'starboard_settings_v1',
            'access_settings',
        }
        assert expected.issubset(table_names)


class TestHandleCRUD:
    async def test_set_and_get(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'tourist')
        handle = await user_db.handles.get_handle(123, 1001)
        assert handle == 'tourist'

    async def test_not_found(self, user_db):
        handle = await user_db.handles.get_handle(999, 1001)
        assert handle is None

    async def test_update_same_user(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'tourist')
        await user_db.handles.set_handle(123, 1001, 'Petr')
        handle = await user_db.handles.get_handle(123, 1001)
        assert handle == 'Petr'

    async def test_duplicate_raises(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'tourist')
        with pytest.raises(UniqueConstraintFailed):
            await user_db.handles.set_handle(456, 1001, 'tourist')

    async def test_remove(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'tourist')
        rc = await user_db.handles.remove_handle('tourist', 1001)
        assert rc == 1
        handle = await user_db.handles.get_handle(123, 1001)
        assert handle is None

    async def test_remove_case_insensitive(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'Tourist')
        rc = await user_db.handles.remove_handle('TOURIST', 1001)
        assert rc == 1

    async def test_get_handles_for_guild(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_handle(3, 1002, 'charlie')
        handles = await user_db.handles.get_handles_for_guild(1001)
        handle_map = dict(handles)
        assert handle_map[1] == 'alice'
        assert handle_map[2] == 'bob'
        assert 3 not in handle_map

    async def test_get_user_id(self, user_db):
        await user_db.handles.set_handle(123, 1001, 'Tourist')
        user_id = await user_db.handles.get_user_id('tourist', 1001)
        assert user_id == 123

    async def test_get_user_id_not_found(self, user_db):
        user_id = await user_db.handles.get_user_id('nonexistent', 1001)
        assert user_id is None


class TestHandleStatus:
    async def test_set_inactive(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_inactive([(1001, 1)])
        handles = await user_db.handles.get_handles_for_guild(1001)
        assert len(handles) == 0

    async def test_update_status(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_inactive([(1001, 1), (1001, 2)])
        rc = await user_db.handles.update_status(1001, [1])
        assert rc == 1
        handles = await user_db.handles.get_handles_for_guild(1001)
        assert len(handles) == 1

    async def test_mark_active_members(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_handle(3, 1002, 'carol')
        change = await user_db.handles.mark_active_members(1001, [2, 4])
        assert change == StatusChange(activated=0, deactivated=1, active=1)
        assert await user_db.handles.get_handles_for_guild(1001) == [(2, 'bob')]
        assert await user_db.handles.get_handles_for_guild(1002) == [(3, 'carol')]

    async def test_mark_active_members_marks_members_who_came_back_active(
        self, user_db
    ):
        # Back while the bot was offline: on_member_join never saw them.
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_inactive([(1001, 2)])

        change = await user_db.handles.mark_active_members(1001, [1, 2])

        assert change == StatusChange(activated=1, deactivated=0, active=2)
        assert await user_db.handles.get_handles_for_guild(1001) == [
            (1, 'alice'),
            (2, 'bob'),
        ]

    async def test_mark_active_members_counts_only_what_changes(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_inactive([(1001, 2)])

        change = await user_db.handles.mark_active_members(1001, [1])

        assert change == StatusChange(activated=0, deactivated=0, active=1)

    @staticmethod
    async def server_of(user_db, active: int) -> list[int]:
        """``active`` members of guild1 with a handle; their ids."""
        ids = list(range(1, active + 1))
        for user_id in ids:
            await user_db.handles.set_handle(user_id, 1001, f'handle{user_id}')
        return ids

    async def test_mark_active_members_refuses_more_than_half_at_once(self, user_db):
        ids = await self.server_of(user_db, 21)

        with pytest.raises(TooManyInactiveError) as refused:
            await user_db.handles.mark_active_members(1001, ids[:10])

        assert (refused.value.count, refused.value.active) == (11, 21)
        assert len(await user_db.handles.get_handles_for_guild(1001)) == 21

    async def test_mark_active_members_allows_half(self, user_db):
        ids = await self.server_of(user_db, 20)

        change = await user_db.handles.mark_active_members(1001, ids[:10])

        assert change == StatusChange(activated=0, deactivated=10, active=10)

    async def test_mark_active_members_allows_fewer_than_ten(self, user_db):
        ids = await self.server_of(user_db, 9)

        change = await user_db.handles.mark_active_members(1001, ids[:0])

        assert change == StatusChange(activated=0, deactivated=9, active=0)

    async def test_mark_active_members_refuses_ten_of_eleven(self, user_db):
        ids = await self.server_of(user_db, 11)

        with pytest.raises(TooManyInactiveError):
            await user_db.handles.mark_active_members(1001, ids[:1])

    async def test_mark_active_members_with_force_marks_them_all(self, user_db):
        ids = await self.server_of(user_db, 21)

        change = await user_db.handles.mark_active_members(1001, ids[:1], force=True)

        assert change == StatusChange(activated=0, deactivated=20, active=1)
        assert await user_db.handles.get_handles_for_guild(1001) == [(1, 'handle1')]

    async def test_a_refusal_still_counts_the_handles_already_inactive_out(
        self, user_db
    ):
        # More than half of those active, not of all: 10 of 19 active.
        ids = await self.server_of(user_db, 25)
        await user_db.handles.set_inactive([(1001, user_id) for user_id in ids[19:]])

        with pytest.raises(TooManyInactiveError) as refused:
            await user_db.handles.mark_active_members(1001, ids[:9])

        assert (refused.value.count, refused.value.active) == (10, 19)


class TestRankUpdates:
    async def test_the_first_claim_of_a_servers_rank_update_is_the_one(self, user_db):
        assert await user_db.rank_updates.claim_rank_update(10, 1950)
        assert not await user_db.rank_updates.claim_rank_update(10, 1950)
        # Each server, and each contest, on its own.
        assert await user_db.rank_updates.claim_rank_update(11, 1950)
        assert await user_db.rank_updates.claim_rank_update(10, 1951)

    async def test_the_servers_that_claimed_a_contest(self, user_db):
        await user_db.rank_updates.claim_rank_update(10, 1950)
        await user_db.rank_updates.claim_rank_update(11, 1950)
        await user_db.rank_updates.claim_rank_update(12, 1951)

        assert await user_db.rank_updates.rank_update_claims(1950) == {10, 11}
        assert await user_db.rank_updates.rank_update_claims(1952) == set()

    async def test_when_rank_updates_were_first_recorded(self, user_db):
        before = time.time()
        # Recorded as the file was made, just before.
        assert before - 60 < await user_db.rank_updates.rank_update_start() <= before


class TestHandleRename:
    async def test_rename_handle(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'old_name')

        assert await user_db.handles.rename_handle(1, 1001, 'old_name', 'New_Name')

        assert await user_db.handles.get_handle(1, 1001) == 'New_Name'

    async def test_a_handle_changed_meanwhile_is_not_renamed(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'linked_since')

        assert not await user_db.handles.rename_handle(1, 1001, 'old_name', 'New_Name')

        assert await user_db.handles.get_handle(1, 1001) == 'linked_since'

    @pytest.mark.parametrize('taken', ['New_Name', 'new_name'])
    async def test_a_handle_another_member_has_is_refused(self, user_db, taken):
        await user_db.handles.set_handle(1, 1001, 'old_name')
        await user_db.handles.set_handle(2, 1001, taken)

        with pytest.raises(UniqueConstraintFailed):
            await user_db.handles.rename_handle(1, 1001, 'old_name', 'New_Name')

        assert await user_db.handles.get_handle(1, 1001) == 'old_name'

    async def test_the_case_alone_may_change(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'new_name')

        assert await user_db.handles.rename_handle(1, 1001, 'new_name', 'New_Name')

        assert await user_db.handles.get_handle(1, 1001) == 'New_Name'

    async def test_another_server_s_member_may_have_it(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'old_name')
        await user_db.handles.set_handle(2, 1002, 'New_Name')

        assert await user_db.handles.rename_handle(1, 1001, 'old_name', 'New_Name')


def cached(handle: str, rating: int | None = 1500, country: str | None = None):
    """An account as the cache stores it."""
    return (handle, None, None, country, None, None, 0, rating, rating, 0, 0, 0, '')


class TestCfUsersForGuild:
    async def test_the_account_is_found_whatever_the_case(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'tourist')
        await user_db.handles.cache_cf_user(cached('Tourist', 3800))

        [(user_id, user)] = await user_db.handles.get_cf_users_for_guild(1001)

        assert (user_id, user.handle, user.rating) == (1, 'Tourist', 3800)

    async def test_a_member_without_a_cached_account_keeps_their_handle(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'tourist')

        [(user_id, user)] = await user_db.handles.get_cf_users_for_guild(1001)

        assert (user_id, user.handle, user.rating, user.country) == (
            1,
            'tourist',
            None,
            None,
        )

    @pytest.mark.parametrize('order', ['exact first', 'exact last'])
    async def test_two_cached_cases_give_one_account_the_exact_one(
        self, user_db, order
    ):
        await user_db.handles.set_handle(1, 1001, 'Tourist')
        accounts = [cached('Tourist', 3800), cached('TOURIST', 1200)]
        for account in accounts if order == 'exact first' else accounts[::-1]:
            await user_db.handles.cache_cf_user(account)

        [(user_id, user)] = await user_db.handles.get_cf_users_for_guild(1001)

        assert (user_id, user.handle, user.rating) == (1, 'Tourist', 3800)

    async def test_only_the_server_s_active_members(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1001, 'bob')
        await user_db.handles.set_handle(3, 1002, 'carol')
        await user_db.handles.set_inactive([(1001, 2)])

        users = await user_db.handles.get_cf_users_for_guild(1001)

        assert [(user_id, user.handle) for user_id, user in users] == [(1, 'alice')]


class TestCfUserCache:
    async def test_cache_and_fetch(self, user_db):
        user_tuple = (
            'Tourist',
            'Gennady',
            'Korotkevich',
            'Belarus',
            'Gomel',
            'ITMO University',
            100,
            3800,
            3800,
            1000,
            2000,
            500,
            'https://example.com/photo.jpg',
        )
        await user_db.handles.cache_cf_user(user_tuple)
        fetched = await user_db.handles.fetch_cf_user('Tourist')
        assert fetched is not None
        assert fetched.handle == 'Tourist'
        assert fetched.rating == 3800

    async def test_not_found(self, user_db):
        fetched = await user_db.handles.fetch_cf_user('nonexistent')
        assert fetched is None

    async def test_case_insensitive(self, user_db):
        user_tuple = (
            'Tourist',
            'Gennady',
            'Korotkevich',
            'Belarus',
            'Gomel',
            'ITMO University',
            100,
            3800,
            3800,
            1000,
            2000,
            500,
            'https://example.com/photo.jpg',
        )
        await user_db.handles.cache_cf_user(user_tuple)
        fetched = await user_db.handles.fetch_cf_user('tourist')
        assert fetched is not None

    async def test_url_fixing(self, user_db):
        user_tuple = (
            'test',
            None,
            None,
            None,
            None,
            None,
            0,
            1500,
            1500,
            0,
            0,
            0,
            '//example.com/photo.jpg',
        )
        await user_db.handles.cache_cf_user(user_tuple)
        fetched = await user_db.handles.fetch_cf_user('test')
        assert fetched.titlePhoto.startswith('https:')


class TestChallenge:
    async def test_new_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        rc = await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        assert rc == 1

    async def test_check_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        result = await user_db.gitgud.check_challenge(3001)
        assert result is not None
        assert result.problem_name == 'Test Problem'
        assert result.rating_delta == 100
        assert (result.contest_id, result.p_index) == (1, 'A')
        assert (result.guild_id, result.handle) == (None, None)

    async def test_a_challenge_keeps_its_server_and_handle(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=7, handle='Given'
        )
        result = await user_db.gitgud.check_challenge(3001)
        assert (result.guild_id, result.handle) == (7, 'Given')

    async def test_check_challenge_none(self, user_db):
        result = await user_db.gitgud.check_challenge('nonexistent')
        assert result is None

    async def test_double_challenge_fails(self, user_db, make_problem):
        prob = make_problem(name='Problem 1', contestId=1, index='A')
        rc1 = await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        assert rc1 == 1
        prob2 = make_problem(name='Problem 2', contestId=2, index='B')
        rc2 = await user_db.gitgud.new_challenge(
            3001, 2000.0, prob2, 200, guild_id=None, handle=None
        )
        assert rc2 == 0

    async def test_complete_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        result = await user_db.gitgud.check_challenge(3001)
        c_id = result[0]
        rc = await user_db.gitgud.complete_challenge(3001, c_id, 2000.0, 100)
        assert rc == 1
        # After completion, no active challenge
        result = await user_db.gitgud.check_challenge(3001)
        assert result is None or result[0] is None

    async def test_skip_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        result = await user_db.gitgud.check_challenge(3001)
        c_id = result[0]
        rc = await user_db.gitgud.skip_challenge(3001, c_id, Gitgud.NOGUD)
        assert rc == 1

    async def test_get_gudgitters(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        gudgitters = await user_db.gitgud.get_gudgitters()
        assert len(gudgitters) >= 1

    async def test_gitlog(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.gitgud.new_challenge(
            3001, 1000.0, prob, 100, guild_id=None, handle=None
        )
        result = await user_db.gitgud.check_challenge(3001)
        c_id = result[0]
        await user_db.gitgud.complete_challenge(3001, c_id, 2000.0, 100)
        log = await user_db.gitgud.gitlog(3001)
        assert len(log) >= 1

    async def _finish(
        self, user_db, make_problem, name, issued, delta, status=None
    ) -> None:
        """Give the member challenge ``name``, then complete it, or skip it
        with ``status``.
        """
        problem = make_problem(name=name)
        await user_db.gitgud.new_challenge(
            3001, issued, problem, delta, guild_id=None, handle=None
        )
        (challenge_id, *_) = await user_db.gitgud.check_challenge(3001)
        if status is None:
            await user_db.gitgud.complete_challenge(
                3001, challenge_id, issued + 1, delta
            )
        else:
            await user_db.gitgud.skip_challenge(3001, challenge_id, status)

    async def test_completed_challenges_add_their_points(self, user_db, make_problem):
        await self._finish(user_db, make_problem, 'P1', 1000.0, 100)
        await self._finish(user_db, make_problem, 'P2', 2000.0, 30)
        await self._finish(user_db, make_problem, 'P3', 3000.0, 50, Gitgud.NOGUD)
        gudgitters = await user_db.gitgud.get_gudgitters()
        assert [tuple(row) for row in gudgitters] == [(3001, 130)]

    async def test_noguds_are_the_problems_the_member_skipped(
        self, user_db, make_problem
    ):
        await self._finish(user_db, make_problem, 'Done', 1000.0, 100)
        await self._finish(user_db, make_problem, 'Skipped', 2000.0, 30, Gitgud.NOGUD)
        await self._finish(
            user_db, make_problem, 'Forced', 3000.0, 30, Gitgud.FORCED_NOGUD
        )
        assert await user_db.gitgud.get_noguds(3001) == {'Skipped'}

    async def test_howgud_counts_the_finished_challenges_alone(
        self, user_db, make_problem
    ):
        await self._finish(user_db, make_problem, 'Done', 1000.0, 100)
        await self._finish(user_db, make_problem, 'Skipped', 2000.0, 30, Gitgud.NOGUD)
        await user_db.gitgud.new_challenge(
            3001, 3000.0, make_problem(name='Open'), 70, guild_id=None, handle=None
        )
        rows = await user_db.gitgud.howgud(3001)
        assert [row.rating_delta for row in rows] == [100]

    async def test_gitlog_lists_the_newest_first(self, user_db, make_problem):
        await self._finish(user_db, make_problem, 'Old', 1000.0, 100)
        await self._finish(user_db, make_problem, 'New', 3000.0, 30, Gitgud.NOGUD)
        await self._finish(
            user_db, make_problem, 'Forced', 2000.0, 30, Gitgud.FORCED_NOGUD
        )
        log = await user_db.gitgud.gitlog(3001)
        # A forced skip isn't the member's to show.
        assert [row.problem_name for row in log] == ['New', 'Old']


class TestDuel:
    async def test_register_and_is_duelist(self, user_db):
        await user_db.duels.register_duelist(1)
        result = await user_db.duels.is_duelist(1)
        assert result is not None

    async def test_is_not_duelist(self, user_db):
        result = await user_db.duels.is_duelist(999)
        assert result is None

    async def test_a_challenge_expires_after_its_time(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        other = await user_db.duels.create_duel(
            3,
            4,
            2000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(other, 2100.0)

        assert [tuple(row) for row in await user_db.duels.get_pending_duels()] == [
            (duel_id, 1000.0 + DUEL_EXPIRY_TIME)
        ]

    async def test_a_draw_is_offered_once_in_an_ongoing_duel(
        self, user_db, make_problem
    ):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        assert await user_db.duels.offer_draw(duel_id, 1) == 0  # still pending
        await user_db.duels.start_duel(duel_id, 1100.0)

        assert await user_db.duels.offer_draw(duel_id, 1) == 1
        assert await user_db.duels.offer_draw(duel_id, 2) == 0  # offered already
        assert (await user_db.duels.check_duel_draw(2)).draw_offered_by == 1

    async def test_create_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        assert duel_id is not None
        assert duel_id > 0

    async def test_a_duel_keeps_its_server_and_handles(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=7,
            challenger_handle='One',
            challengee_handle='Two',
        )
        assert (await user_db.duels.check_duel_accept(2)).guild_id == 7
        await user_db.duels.start_duel(duel_id, 1100.0)
        ongoing = await user_db.duels.check_duel_complete(1)
        assert (
            ongoing.guild_id,
            ongoing.challenger_handle,
            ongoing.challengee_handle,
        ) == (7, 'One', 'Two')
        assert (await user_db.duels.check_duel_draw(2)).guild_id == 7

    async def test_check_duel_challenge(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        result = await user_db.duels.check_duel_challenge(1)
        assert result is not None

    async def test_check_duel_accept(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        result = await user_db.duels.check_duel_accept(2)
        assert result is not None

    async def test_check_duel_decline(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        result = await user_db.duels.check_duel_decline(2)
        assert result is not None

    async def test_check_duel_withdraw(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        result = await user_db.duels.check_duel_withdraw(1)
        assert result is not None

    async def test_start_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        rc = await user_db.duels.start_duel(duel_id, 2000.0)
        assert rc == 1

    async def test_cancel_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        rc = await user_db.duels.cancel_duel(duel_id, Duel.DECLINED)
        assert rc == 1

    async def _pending(self, user_db, make_problem, challenger=1, challengee=2):
        return await user_db.duels.create_duel(
            challenger,
            challengee,
            1000.0,
            make_problem(name='Duel Problem', contestId=1, index='A'),
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )

    async def _finish_time(self, user_db, duel_id):
        row = await user_db.database.fetchone(
            'SELECT finish_time FROM duel WHERE id = ?', (duel_id,)
        )
        return row.finish_time

    async def test_cancel_duel_keeps_when_the_challenge_ended(
        self, user_db, make_problem
    ):
        given = await self._pending(user_db, make_problem)
        await user_db.duels.cancel_duel(given, Duel.EXPIRED, 5000.0)
        assert await self._finish_time(user_db, given) == 5000.0

        before = time.time()
        now = await self._pending(user_db, make_problem)
        await user_db.duels.cancel_duel(now, Duel.WITHDRAWN)
        assert before <= await self._finish_time(user_db, now) <= time.time()

    async def test_cancel_duel_leaves_a_duel_no_longer_pending(
        self, user_db, make_problem
    ):
        duel_id = await self._pending(user_db, make_problem)
        await user_db.duels.start_duel(duel_id, 2000.0)

        assert await user_db.duels.cancel_duel(duel_id, Duel.DECLINED, 5000.0) == 0
        assert await self._finish_time(user_db, duel_id) is None

    @pytest.mark.parametrize('status', [Duel.DECLINED, Duel.WITHDRAWN, Duel.EXPIRED])
    async def test_last_unaccepted_challenge_is_the_latest_that_ended(
        self, user_db, make_problem, status
    ):
        for ended in (3000.0, 4000.0):
            duel_id = await self._pending(user_db, make_problem)
            await user_db.duels.cancel_duel(duel_id, status, ended)

        assert await user_db.duels.last_unaccepted_challenge(1, 2) == 4000.0

    async def test_last_unaccepted_challenge_is_of_one_challenger_and_member(
        self, user_db, make_problem
    ):
        # The other way round, and with another member, don't count.
        back = await self._pending(user_db, make_problem, 2, 1)
        await user_db.duels.cancel_duel(back, Duel.DECLINED, 4000.0)
        other = await self._pending(user_db, make_problem, 1, 3)
        await user_db.duels.cancel_duel(other, Duel.WITHDRAWN, 4000.0)

        assert await user_db.duels.last_unaccepted_challenge(1, 2) is None

    async def test_last_unaccepted_challenge_leaves_out_accepted_ones(
        self, user_db, make_problem
    ):
        pending = await self._pending(user_db, make_problem)
        # Pending, then ongoing, then finished, with a finish time: none count.
        assert await user_db.duels.last_unaccepted_challenge(1, 2) is None
        await user_db.duels.start_duel(pending, 2000.0)
        assert await user_db.duels.last_unaccepted_challenge(1, 2) is None
        await user_db.duels.complete_duel(
            pending, Winner.CHALLENGER, 3000.0, dtype=DuelType.UNOFFICIAL
        )
        assert await user_db.duels.last_unaccepted_challenge(1, 2) is None

    async def test_last_unaccepted_challenge_leaves_out_those_without_a_time(
        self, user_db, make_problem
    ):
        # As challenges ended before cancel_duel kept the time.
        duel_id = await self._pending(user_db, make_problem)
        await user_db.database.execute(
            'UPDATE duel SET status = ? WHERE id = ?', (Duel.WITHDRAWN, duel_id)
        )

        assert await user_db.duels.last_unaccepted_challenge(1, 2) is None

    async def test_complete_duel_challenger_wins(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        rc = await user_db.duels.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        assert rc == 1

    async def test_complete_duel_draw(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        rc = await user_db.duels.complete_duel(
            duel_id,
            Winner.DRAW,
            3000.0,
            dtype=DuelType.UNOFFICIAL,
        )
        assert rc == 1

    async def test_invalidate_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        rc = await user_db.duels.invalidate_duel(duel_id)
        assert rc == 1

    async def test_get_duel_rating(self, user_db):
        await user_db.duels.register_duelist(1)
        rating = await user_db.duels.get_duel_rating(1)
        assert rating == 1500

    async def test_update_duel_rating(self, user_db):
        await user_db.duels.register_duelist(1)
        async with user_db.transaction():
            await user_db.duels.update_duel_rating(1, 50)
        rating = await user_db.duels.get_duel_rating(1)
        assert rating == 1550

    async def test_get_duels(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        await user_db.duels.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        duels = await user_db.duels.get_duels(1)
        assert len(duels) == 1

    async def test_get_duel_wins(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        await user_db.duels.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        wins = await user_db.duels.get_duel_wins(1)
        assert len(wins) == 1

    async def test_get_recent_duels(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        await user_db.duels.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        recent = await user_db.duels.get_recent_duels()
        assert len(recent) >= 1

    async def test_get_num_duel_completed(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.duels.create_duel(
            1,
            2,
            1000.0,
            prob,
            DuelType.OFFICIAL,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )
        await user_db.duels.start_duel(duel_id, 2000.0)
        await user_db.duels.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        count = await user_db.duels.get_num_duel_completed(1)
        assert count == 1


class TestDuelLookups:
    """What the duel lookups give: each filter and order, one at a time."""

    async def _duel(
        self,
        user_db,
        make_problem,
        challenger,
        challengee,
        name='P',
        dtype=DuelType.OFFICIAL,
    ):
        return await user_db.duels.create_duel(
            challenger,
            challengee,
            1000.0,
            make_problem(name=name),
            dtype,
            guild_id=None,
            challenger_handle=None,
            challengee_handle=None,
        )

    async def _played(
        self,
        user_db,
        make_problem,
        challenger,
        challengee,
        winner,
        *,
        name='P',
        start=2000.0,
        end=3000.0,
        dtype=DuelType.OFFICIAL,
    ):
        duel_id = await self._duel(
            user_db, make_problem, challenger, challengee, name, dtype
        )
        await user_db.duels.start_duel(duel_id, start)
        won, lost = (
            (challenger, challengee)
            if winner == Winner.CHALLENGER
            else (challengee, challenger)
        )
        await user_db.duels.complete_duel(duel_id, winner, end, won, lost, 40, dtype)
        return duel_id

    async def _invalid(self, user_db, make_problem, challenger, challengee, name='P'):
        duel_id = await self._duel(user_db, make_problem, challenger, challengee, name)
        await user_db.duels.start_duel(duel_id, 2000.0)
        await user_db.duels.invalidate_duel(duel_id)
        return duel_id

    async def _declined(self, user_db, make_problem, challenger, challengee, name='P'):
        duel_id = await self._duel(user_db, make_problem, challenger, challengee, name)
        await user_db.duels.cancel_duel(duel_id, Duel.DECLINED, 1500.0)
        return duel_id

    async def _ratings(self, user_db, *user_ids):
        return [await user_db.duels.get_duel_rating(u) for u in user_ids]

    async def test_official_complete_duels_in_the_order_they_ended(
        self, user_db, make_problem
    ):
        w = Winner.CHALLENGER
        await self._played(user_db, make_problem, 1, 2, w, end=3000.0)
        await self._played(
            user_db, make_problem, 1, 2, w, end=2000.0, dtype=DuelType.UNOFFICIAL
        )
        await self._invalid(user_db, make_problem, 1, 2)
        await self._played(user_db, make_problem, 1, 2, w, end=1000.0)
        rows = await user_db.duels.get_complete_official_duels()
        assert [row.finish_time for row in rows] == [1000.0, 3000.0]

    async def test_an_unofficial_duel_changes_no_rating(self, user_db, make_problem):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        await self._played(
            user_db, make_problem, 1, 2, Winner.CHALLENGER, dtype=DuelType.UNOFFICIAL
        )
        assert await self._ratings(user_db, 1, 2) == [1500, 1500]

    async def test_a_duel_ended_twice_changes_the_ratings_once(
        self, user_db, make_problem
    ):
        await user_db.duels.register_duelist(1)
        await user_db.duels.register_duelist(2)
        duel_id = await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGER)
        assert await self._ratings(user_db, 1, 2) == [1540, 1460]
        again = await user_db.duels.complete_duel(
            duel_id, Winner.CHALLENGER, 4000.0, 1, 2, 40, DuelType.OFFICIAL
        )
        assert again == 0
        assert await self._ratings(user_db, 1, 2) == [1540, 1460]

    async def test_problem_names_are_of_complete_and_invalid_duels(
        self, user_db, make_problem
    ):
        # Member 1 is on each side of a counted duel and of a left-out one.
        await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGER, name='Done')
        await self._invalid(user_db, make_problem, 2, 1, name='Invalid')
        await self._played(user_db, make_problem, 2, 3, Winner.CHALLENGER, name='Other')
        await self._declined(user_db, make_problem, 1, 2, name='Declined')
        await self._declined(user_db, make_problem, 2, 1, name='DeclinedByMe')
        await self._duel(user_db, make_problem, 1, 2, name='Pending')
        rows = await user_db.duels.get_duel_problem_names(1)
        assert sorted(row.problem_name for row in rows) == ['Done', 'Invalid']

    async def test_a_members_counts(self, user_db, make_problem):
        # Member 1 won once as challenger and once as challengee, lost twice
        # as challenger and three times as challengee, drew as each, declined
        # two challenges, was declined once and had two duels invalidated. Every
        # count differs from what a query pairing the wrong side with the
        # wrong winner, or counting the wrong status, would give.
        # Members 2 and 3 also played and drew each other.
        await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGER)
        await self._played(user_db, make_problem, 2, 1, Winner.CHALLENGEE)
        await self._played(user_db, make_problem, 1, 4, Winner.CHALLENGEE)
        await self._played(user_db, make_problem, 1, 5, Winner.CHALLENGEE)
        await self._played(user_db, make_problem, 3, 1, Winner.CHALLENGER)
        await self._played(user_db, make_problem, 5, 1, Winner.CHALLENGER)
        await self._played(user_db, make_problem, 6, 1, Winner.CHALLENGER)
        await self._played(user_db, make_problem, 1, 3, Winner.DRAW)
        await self._played(user_db, make_problem, 3, 1, Winner.DRAW)
        await self._played(user_db, make_problem, 2, 3, Winner.DRAW)
        await self._played(user_db, make_problem, 2, 3, Winner.CHALLENGER)
        await self._invalid(user_db, make_problem, 1, 2)
        await self._invalid(user_db, make_problem, 1, 3)
        await self._declined(user_db, make_problem, 2, 1)
        await self._declined(user_db, make_problem, 3, 1)
        await self._declined(user_db, make_problem, 1, 2)
        duels = user_db.duels
        assert len(await duels.get_duel_wins(1)) == 2
        assert await duels.get_num_duel_losses(1) == 5
        assert await duels.get_num_duel_draws(1) == 2
        assert await duels.get_num_duel_declined(1) == 2
        assert await duels.get_num_duel_rdeclined(1) == 1
        assert await duels.get_num_duel_completed(1) == 9

    async def test_wins_as_challenger_and_as_challengee(self, user_db, make_problem):
        await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGER, name='A')
        await self._played(user_db, make_problem, 2, 1, Winner.CHALLENGEE, name='B')
        await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGEE, name='Lost')
        rows = await user_db.duels.get_duel_wins(1)
        assert sorted(row.problem_name for row in rows) == ['A', 'B']

    async def test_a_pairs_complete_duels_both_ways_newest_first(
        self, user_db, make_problem
    ):
        w = Winner.CHALLENGER
        # Made in neither start order, so creation order can't stand in for it.
        await self._played(user_db, make_problem, 1, 2, w, name='Mid', start=2000.0)
        await self._played(user_db, make_problem, 2, 1, w, name='New', start=3000.0)
        await self._played(user_db, make_problem, 1, 2, w, name='Old', start=1000.0)
        await self._invalid(user_db, make_problem, 1, 2, name='Invalid')
        # Each of the pair also played member 3, from either side.
        for challenger, challengee in [(1, 3), (3, 1), (2, 3), (3, 2)]:
            await self._played(
                user_db, make_problem, challenger, challengee, w, name='Other'
            )
        rows = await user_db.duels.get_pair_duels(1, 2)
        assert [row.problem_name for row in rows] == ['New', 'Mid', 'Old']

    async def test_a_members_duels_newest_first(self, user_db, make_problem):
        w = Winner.CHALLENGER
        # Made in neither start order, so creation order can't stand in for it.
        await self._played(user_db, make_problem, 1, 2, w, name='Old', start=1000.0)
        await self._played(user_db, make_problem, 1, 2, w, name='New', start=3000.0)
        await self._played(user_db, make_problem, 2, 1, w, name='Mid', start=2000.0)
        await self._played(user_db, make_problem, 2, 3, w, name='Other', start=4000.0)
        await self._invalid(user_db, make_problem, 1, 2, name='Invalid')
        rows = await user_db.duels.get_duels(1)
        assert [row.problem_name for row in rows] == ['New', 'Mid', 'Old']

    async def test_ongoing_duels_alone_newest_first(self, user_db, make_problem):
        await self._played(user_db, make_problem, 5, 6, Winner.CHALLENGER, name='Done')
        older = await self._duel(user_db, make_problem, 1, 2, name='Older')
        await user_db.duels.start_duel(older, 1000.0)
        newer = await self._duel(user_db, make_problem, 3, 4, name='Newer')
        await user_db.duels.start_duel(newer, 3000.0)
        await self._duel(user_db, make_problem, 7, 8, name='Pending')
        await self._declined(user_db, make_problem, 9, 10, name='Declined')
        await self._invalid(user_db, make_problem, 11, 12, name='Invalid')
        rows = await user_db.duels.get_ongoing_duels()
        assert [row.problem_name for row in rows] == ['Newer', 'Older']

    async def test_a_complete_duel_is_not_invalidated(self, user_db, make_problem):
        duel_id = await self._played(user_db, make_problem, 1, 2, Winner.CHALLENGER)
        assert await user_db.duels.invalidate_duel(duel_id) == 0
        row = await user_db.database.fetchone(
            'SELECT status FROM duel WHERE id = ?', (duel_id,)
        )
        assert row.status == Duel.COMPLETE

    async def test_registering_again_keeps_the_rating(self, user_db):
        assert await user_db.duels.register_duelist(1) == 1
        await user_db.database.execute(
            'UPDATE duelist SET rating = 1600 WHERE user_id = 1'
        )
        assert await user_db.duels.register_duelist(1) == 0
        assert await user_db.duels.get_duel_rating(1) == 1600


class TestReminder:
    async def test_set_and_get(self, user_db):
        await user_db.reminders.set_reminder_settings(1001, 5002, 5001, '15')
        result = await user_db.reminders.get_reminder_settings(1001)
        assert result is not None
        assert result[0] == 5002
        assert result[1] == 5001

    async def test_not_found(self, user_db):
        result = await user_db.reminders.get_reminder_settings('nonexistent')
        assert result is None

    async def test_clear(self, user_db):
        await user_db.reminders.set_reminder_settings(1001, 5002, 5001, '15')
        await user_db.reminders.clear_reminder_settings(1001)
        result = await user_db.reminders.get_reminder_settings(1001)
        assert result is None


class TestRankup:
    async def test_set_and_get(self, user_db):
        await user_db.rank_updates.set_rankup_channel(1001, 123456)
        channel_id = await user_db.rank_updates.get_rankup_channel(1001)
        assert channel_id == 123456

    async def test_not_found(self, user_db):
        channel_id = await user_db.rank_updates.get_rankup_channel('nonexistent')
        assert channel_id is None

    async def test_clear(self, user_db):
        await user_db.rank_updates.set_rankup_channel(1001, 123456)
        rc = await user_db.rank_updates.clear_rankup_channel(1001)
        assert rc == 1
        channel_id = await user_db.rank_updates.get_rankup_channel(1001)
        assert channel_id is None


class TestAutoRoleUpdate:
    async def test_enable_and_check(self, user_db):
        await user_db.rank_updates.enable_auto_role_update(1001)
        assert await user_db.rank_updates.has_auto_role_update_enabled(1001) is True

    async def test_not_enabled(self, user_db):
        assert await user_db.rank_updates.has_auto_role_update_enabled(1001) is False

    async def test_disable(self, user_db):
        await user_db.rank_updates.enable_auto_role_update(1001)
        await user_db.rank_updates.disable_auto_role_update(1001)
        assert await user_db.rank_updates.has_auto_role_update_enabled(1001) is False


class TestRatedVC:
    async def test_create_and_get(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001, 2002]
        )
        vc = await user_db.rated_vcs.get_rated_vc(vc_id)
        assert vc is not None
        assert vc.contest_id == 42

    async def test_ongoing_ids(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        ids = await user_db.rated_vcs.get_ongoing_rated_vc_ids()
        assert vc_id in ids

    async def test_finish(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        await user_db.rated_vcs.finish_rated_vc(vc_id)
        ids = await user_db.rated_vcs.get_ongoing_rated_vc_ids()
        assert vc_id not in ids

    async def test_user_ids(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001, 2002]
        )
        user_ids = await user_db.rated_vcs.get_rated_vc_user_ids(vc_id)
        assert set(user_ids) == {2001, 2002}

    async def test_vc_rating_update_and_get(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        await user_db.rated_vcs.update_vc_rating(vc_id, 2001, 1600)
        rating = await user_db.rated_vcs.get_vc_rating(2001)
        assert rating == 1600

    async def test_vc_rating_default(self, user_db):
        rating = await user_db.rated_vcs.get_vc_rating(
            'nonexistent', default_if_not_exist=True
        )
        assert rating == 1500

    async def test_vc_rating_no_default(self, user_db):
        rating = await user_db.rated_vcs.get_vc_rating(
            'nonexistent', default_if_not_exist=False
        )
        assert rating is None

    async def test_vc_rating_of_no_member_is_the_starting_one(self, user_db):
        # A handle in a rated ranklist that no member of the server links.
        assert await user_db.rated_vcs.get_vc_rating(None) == 1500
        assert (
            await user_db.rated_vcs.get_vc_rating(None, default_if_not_exist=False)
            is None
        )

    async def test_vc_rating_history(self, user_db):
        vc_id1 = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        await user_db.rated_vcs.update_vc_rating(vc_id1, 2001, 1600)
        await user_db.rated_vcs.finish_rated_vc(vc_id1)
        vc_id2 = await user_db.rated_vcs.create_rated_vc(
            43, 3000.0, 4000.0, 1001, [2001]
        )
        await user_db.rated_vcs.update_vc_rating(vc_id2, 2001, 1700)
        history = await user_db.rated_vcs.get_vc_rating_history(2001)
        assert len(history) == 2

    async def test_channel_settings(self, user_db):
        await user_db.rated_vcs.set_rated_vc_channel(1001, 123456)
        channel = await user_db.rated_vcs.get_rated_vc_channel(1001)
        assert channel == 123456

    async def test_leave_the_ongoing_one(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1001) == 1
        assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == []


class TestSettingsAndRatedVcLookups:
    """What the reminder, rank update and rated vc lookups give: each filter
    and order, one at a time, with a second server or contest that it must
    leave out.
    """

    async def _rated(self, user_db, contest_id, deltas, guild_id=1001):
        """A rated vc of ``guild_id`` with the members in ``deltas``, finished
        with those deltas.
        """
        vc_id = await user_db.rated_vcs.create_rated_vc(
            contest_id, 0.0, 1.0, guild_id, list(deltas)
        )
        await user_db.rated_vcs.record_rated_vc_results(vc_id, deltas)
        return vc_id

    async def test_clearing_reminders_clears_only_that_server(self, user_db):
        await user_db.reminders.set_reminder_settings(1001, 5002, 5001, '15')
        await user_db.reminders.set_reminder_settings(1002, 6002, 6001, '30')
        await user_db.reminders.clear_reminder_settings(1001)
        assert await user_db.reminders.get_reminder_settings(1001) is None
        assert tuple(await user_db.reminders.get_reminder_settings(1002)) == (
            6002,
            6001,
            '30',
        )

    async def test_clearing_the_rankup_channel_clears_only_that_server(self, user_db):
        await user_db.rank_updates.set_rankup_channel(1001, 11)
        await user_db.rank_updates.set_rankup_channel(1002, 12)
        assert await user_db.rank_updates.clear_rankup_channel(1001) == 1
        assert await user_db.rank_updates.get_rankup_channel(1001) is None
        assert await user_db.rank_updates.get_rankup_channel(1002) == 12

    async def test_automatic_role_updates_are_each_servers_own(self, user_db):
        updates = user_db.rank_updates
        # Off already: nothing to turn off, which the cog answers.
        assert await updates.disable_auto_role_update(1001) == 0
        await updates.enable_auto_role_update(1001)
        assert await updates.has_auto_role_update_enabled(1002) is False
        await updates.enable_auto_role_update(1002)
        assert await updates.disable_auto_role_update(1001) == 1
        assert await updates.has_auto_role_update_enabled(1001) is False
        assert await updates.has_auto_role_update_enabled(1002) is True

    async def test_the_rated_vc_channel_is_each_servers_own(self, user_db):
        await user_db.rated_vcs.set_rated_vc_channel(1001, 10)
        assert await user_db.rated_vcs.get_rated_vc_channel(1002) is None
        # As /access show asks it.
        assert await user_db.get_rated_vc_channel(1002) is None
        assert await user_db.get_rated_vc_channel(1001) == 10

    async def test_the_standings_message_is_its_vcs_own(self, user_db):
        first = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        second = await user_db.rated_vcs.create_rated_vc(43, 0.0, 1.0, 1002, [2002])
        await user_db.rated_vcs.set_rated_vc_standings_message(first, 555)
        vc = await user_db.rated_vcs.get_rated_vc(second)
        assert vc.standings_message_id is None
        # So a member of the other one who leaves now is taken out of it.
        assert (
            await user_db.rated_vcs.leave_rated_vc(second, 2002, now=5.0)
            == RatedVcLeave.FREE
        )

    async def test_the_latest_rating_is_that_of_the_newest_rated_vc(self, user_db):
        await user_db.handles.set_handle(2001, 1001, 'alice')
        first = await self._rated(user_db, 41, {2001: 100})
        second = await self._rated(user_db, 42, {2001: -50})
        # Each finish starts from the latest rating: 1550, not 1600.
        third = await self._rated(user_db, 43, {2001: 10})
        # In an ongoing one, not rated yet.
        await user_db.rated_vcs.create_rated_vc(44, 0.0, 1.0, 1001, [2001])

        assert await user_db.rated_vcs.get_vc_rating(2001) == 1560
        assert await user_db.rated_vcs.get_vc_ratings_for_guild(1001) == [
            (2001, 'alice', 1560)
        ]
        assert sorted(
            tuple(row) for row in await user_db.rated_vcs.get_vc_rating_history(2001)
        ) == [(first, 1600), (second, 1550), (third, 1560)]
        assert [
            tuple(row) for row in await user_db.rated_vcs.get_rated_vc_results(third)
        ] == [(2001, 'alice', 1560, 1550)]

    async def test_results_are_of_rated_rows_only(self, user_db):
        await self._rated(user_db, 41, {2001: 100})
        # Unrated rows of finished vcs, as older data can hold; the bot no
        # longer writes them. Finished with no ratings: its row stays unrated.
        skipped = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.finish_rated_vc(skipped)
        # 2002 is left out of the deltas, so is never rated for it.
        last = await user_db.rated_vcs.create_rated_vc(43, 0.0, 1.0, 1001, [2001, 2002])
        await user_db.rated_vcs.record_rated_vc_results(last, {2001: 20})

        assert [
            tuple(row) for row in await user_db.rated_vcs.get_rated_vc_results(last)
        ] == [(2001, None, 1620, 1600)]

    async def test_a_finish_reads_its_own_vcs_status(self, user_db):
        # Another server's vc, ongoing, and first by id and by status.
        await user_db.rated_vcs.create_rated_vc(41, 0.0, 1.0, 1002, [2002])
        finished = await self._rated(user_db, 42, {2001: 10})
        await user_db.rated_vcs.set_rated_vc_results_post(finished, ResultsPost.DONE)

        # A finish tried again.
        changes = await user_db.rated_vcs.record_rated_vc_results(
            finished, {2001: 30}, finished_at=0.5
        )

        assert changes == {}
        vc = await user_db.rated_vcs.get_rated_vc(finished)
        assert (vc.results_post, vc.finish_time) == (ResultsPost.DONE, 1.0)
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == []

    async def test_results_left_to_post_come_oldest_first(self, user_db):
        older = await self._rated(user_db, 41, {2001: 10})
        # Its post started and failed, so it sorts after in the index.
        await user_db.rated_vcs.set_rated_vc_results_post(older, ResultsPost.STARTED)
        newer = await self._rated(user_db, 42, {2002: 10})
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == [older, newer]

    async def test_a_member_who_sat_out_keeps_their_earlier_vcs(self, user_db):
        first = await self._rated(user_db, 41, {2001: 10})
        await self._rated(user_db, 42, {2001: None, 2002: 5})
        assert await rows(
            user_db,
            'SELECT vc_id, rating FROM rated_vc_users WHERE user_id = 2001',
        ) == [(first, 1510)]
        assert await user_db.rated_vcs.get_vc_rating(2001) == 1510

    async def test_the_server_ratings_are_of_its_active_members(self, user_db):
        await user_db.handles.set_handle(2001, 1001, 'alice')
        await user_db.handles.set_handle(2002, 1001, 'bob')
        await self._rated(user_db, 41, {2001: 10, 2002: 20})
        await user_db.handles.set_inactive([(1001, 2002)])
        assert await user_db.rated_vcs.get_vc_ratings_for_guild(1001) == [
            (2001, 'alice', 1510)
        ]

    async def test_the_ongoing_vc_of_a_member_is_one_they_are_in(self, user_db):
        await self._rated(user_db, 41, {2001: 10})
        ongoing = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1002, [2002])
        assert await user_db.rated_vcs.get_ongoing_rated_vc_of(2001) is None
        assert (await user_db.rated_vcs.get_ongoing_rated_vc_of(2002)).id == ongoing

    async def test_leaving_late_marks_only_that_vc(self, user_db):
        first = await self._rated(user_db, 41, {2001: 10})
        ongoing = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.set_rated_vc_standings_message(ongoing, 555)
        assert (
            await user_db.rated_vcs.leave_rated_vc(ongoing, 2001, now=7.0)
            == RatedVcLeave.LATE
        )
        assert [
            tuple(m) for m in await user_db.rated_vcs.get_rated_vc_members(first)
        ] == [(2001, None)]
        assert [
            tuple(m) for m in await user_db.rated_vcs.get_rated_vc_members(ongoing)
        ] == [(2001, 7.0)]


class TestStarboard:
    async def test_add_and_get_emoji(self, user_db):
        await user_db.starboard.add_starboard_emoji(1001, 'star', 5, 0xFFAA10)
        await user_db.starboard.set_starboard_channel(1001, 'star', 123456)
        entry = await user_db.starboard.get_starboard_entry(1001, 'star')
        assert entry is not None
        channel_id, threshold, color = entry
        assert channel_id == 123456
        assert threshold == 5

    async def test_not_found(self, user_db):
        entry = await user_db.starboard.get_starboard_entry(1001, 'nonexistent')
        assert entry is None

    async def test_a_channel_without_the_emoji_is_no_entry(self, user_db):
        # /starboard here before /starboard add, or after /starboard delete:
        # the listener asks at every reaction, which must not raise.
        await user_db.starboard.set_starboard_channel(1001, 'star', 123456)
        entry = await user_db.starboard.get_starboard_entry(1001, 'star')
        assert entry is None

    async def test_delete_emoji(self, user_db):
        await user_db.starboard.add_starboard_emoji(1001, 'star', 5, 0xFFAA10)
        await user_db.starboard.set_starboard_channel(1001, 'star', 123)
        await user_db.starboard.set_starboard_channel(1001, 'heart', 123)
        assert await user_db.starboard.delete_starboard_emoji(1001, 'star') is True
        assert await user_db.starboard.get_starboard_emojis(1001) == ['heart']
        assert await user_db.starboard.delete_starboard_emoji(1001, 'star') is False

    async def test_update_threshold(self, user_db):
        await user_db.starboard.add_starboard_emoji(1001, 'star', 5, 0xFFAA10)
        rc = await user_db.starboard.update_starboard_threshold(1001, 'star', 10)
        assert rc == 1

    async def test_update_color(self, user_db):
        await user_db.starboard.add_starboard_emoji(1001, 'star', 5, 0xFFAA10)
        rc = await user_db.starboard.update_starboard_color(1001, 'star', 0xFF0000)
        assert rc == 1

    async def test_message_add_and_exists(self, user_db):
        await user_db.starboard.add_starboard_message(4001, 4002, 1001, 'star')
        exists = await user_db.starboard.check_exists_starboard_message(4001, 'star')
        assert exists is True

    async def test_message_not_exists(self, user_db):
        exists = await user_db.starboard.check_exists_starboard_message(
            'nonexistent', 'star'
        )
        assert exists is False

    async def test_remove_message_by_original(self, user_db):
        await user_db.starboard.add_starboard_message(4001, 4002, 1001, 'star')
        rc = await user_db.starboard.remove_starboard_message(
            original_msg_id=4001, emoji='star'
        )
        assert rc == 1

    async def test_a_repost_keeps_its_channel(self, user_db):
        await user_db.starboard.add_starboard_message(11, 12, 1001, 'star', 13)
        await user_db.starboard.add_starboard_message(11, 14, 1001, 'heart')
        reposts = await user_db.starboard.get_starboard_reposts(11)
        assert sorted(reposts) == [('heart', 14, None), ('star', 12, 13)]
        assert await user_db.starboard.get_starboard_reposts(99) == []

    async def test_deleting_a_message_deletes_its_reposts_until_switched_off(
        self, user_db
    ):
        assert await user_db.starboard.get_starboard_follow_deletes(1)
        await user_db.starboard.set_starboard_follow_deletes(1, False)
        assert not await user_db.starboard.get_starboard_follow_deletes(1)
        assert await user_db.starboard.get_starboard_follow_deletes(2)
        await user_db.starboard.set_starboard_follow_deletes(1, True)
        assert await user_db.starboard.get_starboard_follow_deletes(1)

    async def test_the_server_s_emojis_are_those_added_or_with_a_channel(self, user_db):
        await user_db.starboard.add_starboard_emoji(1, 'star', 5, 0)
        await user_db.starboard.set_starboard_channel(1, 'star', 9)
        await user_db.starboard.set_starboard_channel(1, 'heart', 9)
        await user_db.starboard.add_starboard_emoji(2, 'fire', 5, 0)
        assert await user_db.starboard.get_starboard_emojis(1) == ['heart', 'star']
        assert await user_db.starboard.get_starboard_emojis(3) == []

    async def test_a_repost_leads_to_its_original(self, user_db):
        await user_db.starboard.add_starboard_message(11, 12, 1001, 'star', 13)
        assert await user_db.starboard.get_starboard_original(12) == (11, 'star')
        assert await user_db.starboard.get_starboard_original(11) is None

    async def test_remove_message_by_starboard_id(self, user_db):
        await user_db.starboard.add_starboard_message(4001, 4002, 1001, 'star')
        rc = await user_db.starboard.remove_starboard_message(starboard_msg_id=4002)
        assert rc == 1

    async def test_clear_channel(self, user_db):
        await user_db.starboard.set_starboard_channel(1001, 'star', 123456)
        rc = await user_db.starboard.clear_starboard_channel(1001, 'star')
        assert rc == 1


@asynccontextmanager
async def opened(path):
    """A UserDbConn on the database file at path, closed afterwards."""
    db = UserDbConn(str(path))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


def committed_access_rows(path):
    """The access_settings rows an independent connection sees: the committed ones."""
    with closing(sqlite3.connect(path)) as reader:
        query = 'SELECT guild_id, settings FROM access_settings ORDER BY guild_id'
        return reader.execute(query).fetchall()


class TestAccessSettings:
    async def test_table_columns(self, user_db):
        rows = await user_db.database.fetchall('PRAGMA table_info(access_settings)')
        columns = [(col.name, col.type, col.notnull, col.pk) for col in rows]
        assert columns == [('guild_id', 'INTEGER', 0, 1), ('settings', 'TEXT', 1, 0)]

    async def test_empty(self, user_db):
        assert await user_db.get_all_access_settings() == []

    async def test_set_and_get(self, user_db):
        assert await user_db.set_access_settings(123, '{"version": 1}') is None
        assert await user_db.get_all_access_settings() == [(123, '{"version": 1}')]

    async def test_set_replaces_only_that_server(self, user_db):
        await user_db.set_access_settings(1, 'first')
        await user_db.set_access_settings(2, 'other')
        await user_db.set_access_settings(1, 'second')
        assert await user_db.get_all_access_settings() == [(1, 'second'), (2, 'other')]

    async def test_sorted_by_guild_id_as_a_number(self, user_db):
        # Neither the insertion order nor the text order ('10' < '9') is this one.
        largest = 2**63 - 1
        for guild_id in (10, largest, 9):
            await user_db.set_access_settings(guild_id, f'settings of {guild_id}')
        assert await user_db.get_all_access_settings() == [
            (9, 'settings of 9'),
            (10, 'settings of 10'),
            (largest, f'settings of {largest}'),
        ]

    async def test_guild_id_stored_as_an_integer(self, user_db):
        # As in the other tables, so a hand-written query finds the row.
        await user_db.set_access_settings(2**63 - 1, '{}')
        row = await user_db.database.fetchone(
            'SELECT guild_id, typeof(guild_id) AS kind FROM access_settings'
        )
        assert (row.guild_id, row.kind) == (2**63 - 1, 'integer')

    @pytest.mark.parametrize(
        'settings',
        [
            '',
            '{"version": 1, "limits": {"duel *": {"off": true}}}',
            'Ünïcödé "quotes" \\ backslash\nnewline',
            "'); DROP TABLE access_settings; --",
            '{}' + ' ' * 200_000,
        ],
        ids=['empty', 'json', 'unicode', 'sql', 'large'],
    )
    async def test_settings_kept_exactly(self, user_db, settings):
        await user_db.set_access_settings(7, settings)
        assert await user_db.get_all_access_settings() == [(7, settings)]

    async def test_write_is_committed_when_it_returns(self, tmp_path):
        # Callers update their memory next, so the database must already hold it.
        path = tmp_path / 'user.db'
        async with opened(path) as db:
            await db.set_access_settings(5, '{"version": 1}')
            assert committed_access_rows(path) == [(5, '{"version": 1}')]

    async def test_concurrent_writes_are_all_committed(self, tmp_path):
        path = tmp_path / 'user.db'
        guild_ids = range(1, 21)
        async with opened(path) as db:
            await asyncio.gather(
                *(db.set_access_settings(g, f'settings of {g}') for g in guild_ids)
            )
            assert await db.get_all_access_settings() == [
                (g, f'settings of {g}') for g in guild_ids
            ]
            assert len(committed_access_rows(path)) == len(guild_ids)

    async def test_settings_survive_a_restart(self, tmp_path):
        path = tmp_path / 'user.db'
        async with opened(path) as db:
            await db.set_access_settings(5, 'kept')
        async with opened(path) as db:
            assert await db.get_all_access_settings() == [(5, 'kept')]

    async def test_older_database_gains_the_table(self, tmp_path):
        # A database from before access settings, and before versions: every
        # other table, with its data.
        path = tmp_path / 'user.db'
        async with opened(path) as db:
            await db.handles.set_handle(1, 2, 'tourist')
            await db.database.execute('DROP TABLE access_settings')
            await db.database.execute('DROP TABLE schema_version')
        async with opened(path) as db:
            assert await db.get_all_access_settings() == []
            assert await db.handles.get_handle(1, 2) == 'tourist'

    @pytest.mark.parametrize(
        ('guild_id', 'settings'),
        [
            ('123', '{}'),
            (True, '{}'),
            (123.0, '{}'),
            (None, '{}'),
            (123, None),
            (123, b'{}'),
            (123, {'version': 1}),
        ],
    )
    async def test_refuses_other_types(self, user_db, guild_id, settings):
        with pytest.raises(TypeError):
            await user_db.set_access_settings(guild_id, settings)
        assert await user_db.get_all_access_settings() == []

    @pytest.mark.parametrize('guild_id', ['guild1', 1.5, b'1', str(2**64)])
    async def test_a_row_without_a_server_id_is_refused(self, user_db, guild_id):
        # Only hand edits could write one: the table holds integers alone.
        with pytest.raises(sqlite3.IntegrityError):
            await user_db.database.execute(
                'INSERT INTO access_settings (guild_id, settings) VALUES (?, ?)',
                (guild_id, '{}'),
            )
        assert await user_db.get_all_access_settings() == []

    async def test_a_row_it_cannot_have_written_fails_the_read(self, user_db):
        # Only a hand edit makes one; skipping it could drop a server's limits.
        await user_db.set_access_settings(2, '{}')
        await user_db.database.execute(
            'INSERT INTO access_settings (guild_id, settings) VALUES (?, ?)',
            (1, b'{}'),
        )
        with pytest.raises(ValueError, match='access_settings'):
            await user_db.get_all_access_settings()


# Every change of several statements is atomic


async def rows(user_db, query, params=()):
    return [tuple(row) for row in await user_db.database.fetchall(query, params)]


async def open_duel(user_db, make_problem, challenger, challengee):
    return await user_db.duels.create_duel(
        challenger,
        challengee,
        1000.0,
        make_problem(),
        DuelType.OFFICIAL,
        guild_id=None,
        challenger_handle=None,
        challengee_handle=None,
    )


class TestFailureLeavesNoTrace:
    async def test_new_challenge(self, user_db, make_problem):
        async def change():
            await user_db.gitgud.new_challenge(
                3001, 1000.0, make_problem(), 100, guild_id=None, handle=None
            )

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 4
        assert (await user_db.gitgud.check_challenge(3001))[2] == make_problem().name

    @pytest.mark.parametrize('end', ['complete', 'skip'])
    async def test_ending_a_challenge(self, user_db, make_problem, end):
        await user_db.gitgud.new_challenge(
            3001, 1000.0, make_problem(), 100, guild_id=None, handle=None
        )
        (challenge_id, *_) = await user_db.gitgud.check_challenge(3001)

        async def change():
            if end == 'complete':
                await user_db.gitgud.complete_challenge(3001, challenge_id, 2000.0, 100)
            else:
                await user_db.gitgud.skip_challenge(3001, challenge_id, Gitgud.NOGUD)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await user_db.gitgud.check_challenge(3001) is None

    async def test_create_duel(self, user_db, make_problem):
        async def change():
            await open_duel(user_db, make_problem, 1, 2)

        # The database checks the members, as it stores the duel.
        assert await fails_cleanly_at_every_statement(user_db.database, change) == 1
        assert await user_db.duels.check_duel_challenge(2)

    async def test_complete_duel(self, user_db, make_problem):
        for user_id in (1, 2):
            await user_db.duels.register_duelist(user_id)
        duelid = await open_duel(user_db, make_problem, 1, 2)
        await user_db.duels.start_duel(duelid, 1500.0)

        async def change():
            await user_db.duels.complete_duel(
                duelid, Winner.CHALLENGER, 2000.0, 1, 2, 20
            )

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await rows(user_db, 'SELECT user_id, rating FROM duelist') == [
            (1, 1520),
            (2, 1480),
        ]

    async def test_create_rated_vc(self, user_db):
        async def change():
            await user_db.rated_vcs.create_rated_vc(
                42, 1000.0, 2000.0, 1001, [2001, 2002]
            )

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await rows(user_db, 'SELECT user_id FROM rated_vc_users') == [
            (2001,),
            (2002,),
        ]

    async def test_record_rated_vc_results(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001, 2002]
        )

        async def change():
            await user_db.rated_vcs.record_rated_vc_results(
                vc_id, {2001: 50, 2002: None}
            )

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 5
        assert await rows(user_db, 'SELECT user_id, rating FROM rated_vc_users') == [
            (2001, 1550)
        ]
        assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == []

    async def test_mark_active_members(self, user_db):
        await user_db.handles.set_handle(1, 10, 'alice')
        await user_db.handles.set_handle(2, 10, 'bob')
        await user_db.handles.set_inactive([(10, 2)])

        async def change():
            await user_db.handles.mark_active_members(10, [2])

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await user_db.handles.get_handles_for_guild(10) == [(2, 'bob')]

    async def test_rename_handle(self, user_db):
        await user_db.handles.set_handle(1, 10, 'old_name')

        async def change():
            await user_db.handles.rename_handle(1, 10, 'old_name', 'New_Name')

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 2
        assert await user_db.handles.get_handle(1, 10) == 'New_Name'

    async def test_delete_starboard_emoji(self, user_db):
        await user_db.starboard.add_starboard_emoji(1001, 'star', 5, 0xFFAA10)
        await user_db.starboard.set_starboard_channel(1001, 'star', 123)

        async def change():
            await user_db.starboard.delete_starboard_emoji(1001, 'star')

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 2
        assert await user_db.starboard.get_starboard_emojis(1001) == []


class TestWritersInterleaved:
    async def test_a_refused_cancel_never_undoes_a_duel_being_created(
        self, user_db, make_problem
    ):
        # It used to roll back the shared connection, and with it the new duel,
        # whose challenge was then posted.
        async with pause_at(user_db.database, 'INSERT INTO duel', after=True) as pause:
            creating = asyncio.create_task(open_duel(user_db, make_problem, 1, 2))
            await pause.reached.wait()
            cancelling = asyncio.create_task(
                user_db.duels.cancel_duel(999, Duel.DECLINED)
            )
            await asyncio.sleep(0.02)
            assert not cancelling.done()  # it waits for the duel
            pause.release.set()
            duelid = await creating
            assert await cancelling == 0
        assert await rows(user_db, 'SELECT id, status FROM duel') == [
            (duelid, Duel.PENDING)
        ]

    async def test_a_refused_cancel_never_undoes_a_rated_vc_being_created(
        self, user_db
    ):
        async with pause_at(
            user_db.database, 'INSERT INTO rated_vcs', after=True
        ) as pause:
            creating = asyncio.create_task(
                user_db.rated_vcs.create_rated_vc(
                    42, 1000.0, 2000.0, 1001, [2001, 2002]
                )
            )
            await pause.reached.wait()
            cancelling = asyncio.create_task(
                user_db.duels.cancel_duel(999, Duel.DECLINED)
            )
            pause.release.set()
            vc_id = await creating
            assert await cancelling == 0
        assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [2001, 2002]

    async def test_a_cancel_never_commits_half_of_a_failed_create(
        self, user_db, make_problem
    ):
        duelid = await open_duel(user_db, make_problem, 1, 2)
        async with pause_at(user_db.database, 'INSERT INTO rated_vc_users') as pause:
            creating = asyncio.create_task(
                user_db.rated_vcs.create_rated_vc(42, 1000.0, 2000.0, 1001, [2001])
            )
            await pause.reached.wait()
            cancelling = asyncio.create_task(
                user_db.duels.cancel_duel(duelid, Duel.DECLINED)
            )
            pause.error = InjectedFault('disk I/O error')
            pause.release.set()
            with pytest.raises(InjectedFault):
                await creating
            assert await cancelling == 1
        assert await rows(user_db, 'SELECT id FROM rated_vcs') == []
        assert await rows(user_db, 'SELECT status FROM duel') == [(Duel.DECLINED,)]
        assert_no_open_transaction(user_db.database)

    async def test_two_challenges_to_one_member_make_one_duel(
        self, user_db, make_problem
    ):
        # The first is held right after it stores its duel, before it
        # commits: the second may not store one meanwhile.
        alice, bob, carol = 1, 2, 3
        async with pause_at(user_db.database, 'INSERT INTO duel', after=True) as pause:
            first = asyncio.create_task(open_duel(user_db, make_problem, alice, carol))
            await pause.reached.wait()
            second = asyncio.create_task(open_duel(user_db, make_problem, bob, carol))
            await asyncio.sleep(0.02)
            pause.release.set()
            duelid = await first
            with pytest.raises(DuelistBusyError) as busy:
                await second
        assert busy.value.user_id == carol
        assert await rows(user_db, 'SELECT id, challenger FROM duel') == [
            (duelid, alice)
        ]

    async def test_two_rated_vcs_with_one_member_make_one(self, user_db):
        # The first is held right after its check, before it stores its vc.
        async with pause_at(user_db.database, 'JOIN rated_vcs', after=True) as pause:
            first = asyncio.create_task(
                user_db.rated_vcs.create_rated_vc(
                    42, 1000.0, 2000.0, 1001, [2001, 2002]
                )
            )
            await pause.reached.wait()
            second = asyncio.create_task(
                user_db.rated_vcs.create_rated_vc(
                    43, 1000.0, 2000.0, 1001, [2002, 2003]
                )
            )
            await asyncio.sleep(0.02)
            pause.release.set()
            vc_id = await first
            with pytest.raises(RatedVcBusyError) as busy:
                await second
        assert busy.value.user_ids == [2002]
        assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [vc_id]

    async def test_a_member_taken_out_while_a_vc_finishes_stays_out(self, user_db):
        # The finish reckons its results from the members it read before
        # asking Codeforces; one taken out meanwhile is neither rated nor put
        # back.
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001, 2002]
        )
        deltas = {2001: 10, 2002: 20}
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2002, 1001) == 1

        changes = await user_db.rated_vcs.record_rated_vc_results(vc_id, deltas)

        assert changes == {2001: (1500, 1510)}
        assert await rows(user_db, 'SELECT user_id, rating FROM rated_vc_users') == [
            (2001, 1510)
        ]

    async def test_a_finished_vc_is_left_as_it_is(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        await user_db.rated_vcs.finish_rated_vc(vc_id)
        assert await user_db.rated_vcs.record_rated_vc_results(vc_id, {2001: 10}) == {}
        assert await rows(user_db, 'SELECT rating FROM rated_vc_users') == [(None,)]


class TestDuelInvariant:
    @pytest.mark.parametrize(
        ('challenger', 'challengee', 'busy'),
        [(1, 3, 1), (3, 2, 2), (2, 1, 2)],
        ids=['challenger', 'challengee', 'both: the challenger first'],
    )
    async def test_a_member_in_a_duel_can_t_be_in_another(
        self, user_db, make_problem, challenger, challengee, busy
    ):
        await open_duel(user_db, make_problem, 1, 2)
        with pytest.raises(DuelistBusyError) as refused:
            await open_duel(user_db, make_problem, challenger, challengee)
        assert refused.value.user_id == busy
        assert len(await rows(user_db, 'SELECT id FROM duel')) == 1

    async def test_a_member_whose_duel_ended_can_duel_again(
        self, user_db, make_problem
    ):
        duelid = await open_duel(user_db, make_problem, 1, 2)
        await user_db.duels.cancel_duel(duelid, Duel.DECLINED)
        assert await open_duel(user_db, make_problem, 2, 1) != duelid

    async def test_a_rating_step_outside_a_transaction_is_refused(self, user_db):
        await user_db.duels.register_duelist(1)
        with pytest.raises(RuntimeError, match='step of a transaction'):
            await user_db.duels.update_duel_rating(1, 50)
        assert await user_db.duels.get_duel_rating(1) == 1500

    async def test_a_rating_step_rolled_back_leaves_nothing(self, user_db):
        await user_db.duels.register_duelist(1)
        with pytest.raises(ValueError, match='undo'):
            async with user_db.transaction():
                await user_db.duels.update_duel_rating(1, 50)
                raise ValueError('undo')
        assert await user_db.duels.get_duel_rating(1) == 1500


class TestRatedVcMembers:
    async def test_a_member_in_an_ongoing_one_is_named(self, user_db):
        await user_db.rated_vcs.create_rated_vc(42, 1000.0, 2000.0, 1001, [2001, 2002])
        with pytest.raises(RatedVcBusyError) as busy:
            await user_db.rated_vcs.create_rated_vc(
                43, 1000.0, 2000.0, 1001, [2003, 2002, 2001]
            )
        assert busy.value.user_ids == [2002, 2001]
        assert len(await user_db.rated_vcs.get_ongoing_rated_vc_ids()) == 1

    async def test_a_member_whose_contest_finished_can_take_another(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001]
        )
        await user_db.rated_vcs.finish_rated_vc(vc_id)
        assert (
            await user_db.rated_vcs.create_rated_vc(43, 1000.0, 2000.0, 1001, [1])
            != vc_id
        )
        assert await user_db.rated_vcs.create_rated_vc(44, 0.0, 1.0, 1001, [2001])

    @pytest.mark.parametrize('user_ids', [[], [2001, 2001]], ids=['none', 'twice'])
    async def test_a_list_without_each_member_once_is_refused(self, user_db, user_ids):
        with pytest.raises(ValueError):
            await user_db.rated_vcs.create_rated_vc(42, 1000.0, 2000.0, 1001, user_ids)
        assert await rows(user_db, 'SELECT id FROM rated_vcs') == []

    async def test_results_rate_each_member_once(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2001, 2002, 2003]
        )
        await user_db.rated_vcs.update_vc_rating(
            vc_id, 2003, 1700
        )  # by a finish tried before

        changes = await user_db.rated_vcs.record_rated_vc_results(
            vc_id, {2001: 40, 2002: None, 2003: 99}
        )

        assert changes == {2001: (1500, 1540)}
        assert await rows(
            user_db, 'SELECT user_id, rating FROM rated_vc_users ORDER BY user_id'
        ) == [(2001, 1540), (2003, 1700)]
        assert (await user_db.rated_vcs.get_rated_vc(vc_id)).status == RatedVC.FINISHED

    async def test_leaving_removes_only_from_this_servers_ongoing_one(self, user_db):
        await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1002, [2001])
        # Another server's contest is its own to manage.
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1001) == 0
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1002) == 1

    async def test_leaving_removes_only_from_the_ongoing_one(self, user_db):
        old = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.record_rated_vc_results(old, {2001: 10})
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1001) == 0
        new = await user_db.rated_vcs.create_rated_vc(43, 2.0, 3.0, 1001, [2001])
        assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1001) == 1
        assert await user_db.rated_vcs.get_rated_vc_user_ids(new) == []
        assert await user_db.rated_vcs.get_vc_rating(2001) == 1510

    async def test_leaving_one_contest_leaves_only_it_while_it_is_ongoing(
        self, user_db
    ):
        old = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001, 2002])
        await user_db.rated_vcs.record_rated_vc_results(old, {2001: 10, 2002: 20})
        new = await user_db.rated_vcs.create_rated_vc(43, 2.0, 3.0, 1001, [2001, 2002])

        # A finished contest keeps its members, and their ratings.
        assert (
            await user_db.rated_vcs.leave_rated_vc(old, 2001, now=5.0)
            is RatedVcLeave.NOT_IN
        )
        assert (
            await user_db.rated_vcs.leave_rated_vc(new, 2003, now=5.0)
            is RatedVcLeave.NOT_IN
        )
        assert (
            await user_db.rated_vcs.leave_rated_vc(new, 2001, now=5.0)
            is RatedVcLeave.FREE
        )

        assert await user_db.rated_vcs.get_rated_vc_user_ids(old) == [2001, 2002]
        assert await user_db.rated_vcs.get_rated_vc_user_ids(new) == [2002]

    async def test_leaving_before_the_first_standings_takes_the_member_out(
        self, user_db
    ):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 0.0, 9.0, 1001, [2001, 2002]
        )

        assert (
            await user_db.rated_vcs.leave_rated_vc(vc_id, 2001, now=1.0)
            is RatedVcLeave.FREE
        )

        assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [2002]
        assert await user_db.rated_vcs.get_ongoing_rated_vc_of(2001) is None
        assert (
            await user_db.rated_vcs.leave_rated_vc(vc_id, 2001, now=2.0)
            is RatedVcLeave.NOT_IN
        )

    async def test_leaving_after_the_first_standings_keeps_the_member(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 0.0, 9.0, 1001, [2001, 2002]
        )
        await user_db.rated_vcs.set_rated_vc_standings_message(vc_id, 77)

        assert (
            await user_db.rated_vcs.leave_rated_vc(vc_id, 2001, now=3.0)
            is RatedVcLeave.LATE
        )
        # Leaving again changes nothing: they left at 3.
        assert (
            await user_db.rated_vcs.leave_rated_vc(vc_id, 2001, now=4.0)
            is RatedVcLeave.ALREADY_LEFT
        )

        members = await user_db.rated_vcs.get_rated_vc_members(vc_id)
        assert sorted((m.user_id, m.left_at) for m in members) == [
            (2001, 3.0),
            (2002, None),
        ]
        # Still in it, so in no other until it ends.
        assert (await user_db.rated_vcs.get_ongoing_rated_vc_of(2001)).id == vc_id
        with pytest.raises(RatedVcBusyError):
            await user_db.rated_vcs.create_rated_vc(43, 5.0, 9.0, 1001, [2001])
        # And it still rates them.
        changes = await user_db.rated_vcs.record_rated_vc_results(
            vc_id, {2001: -20, 2002: 20}
        )
        assert changes == {2001: (1500, 1480), 2002: (1500, 1520)}

    async def test_the_ongoing_contest_of_a_member_is_found_in_any_server(
        self, user_db
    ):
        old = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.record_rated_vc_results(old, {2001: 10})
        assert await user_db.rated_vcs.get_ongoing_rated_vc_of(2001) is None

        new = await user_db.rated_vcs.create_rated_vc(43, 2.0, 3.0, 1002, [2001])

        found = await user_db.rated_vcs.get_ongoing_rated_vc_of(2001)
        assert (found.id, found.guild_id) == (new, 1002)
        assert await user_db.rated_vcs.get_ongoing_rated_vc_of(2002) is None


class TestRatedVcPosts:
    async def results_post(self, user_db, vc_id):
        return (await user_db.rated_vcs.get_rated_vc(vc_id)).results_post

    async def test_a_contest_that_runs_has_no_post_state(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])

        assert await self.results_post(user_db, vc_id) is None
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == []

    async def test_a_contest_finished_with_its_results_has_them_to_post(self, user_db):
        posted = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.record_rated_vc_results(posted, {2001: 10}, post=True)
        unposted = await user_db.rated_vcs.create_rated_vc(43, 2.0, 3.0, 1001, [2001])
        await user_db.rated_vcs.record_rated_vc_results(
            unposted, {2001: 10}, post=False
        )

        assert await self.results_post(user_db, posted) == ResultsPost.NOT_STARTED
        assert await self.results_post(user_db, unposted) == ResultsPost.DONE
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == [posted]

        await user_db.rated_vcs.set_rated_vc_results_post(posted, ResultsPost.STARTED)
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == [posted]
        await user_db.rated_vcs.set_rated_vc_results_post(posted, ResultsPost.DONE)
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == []

    async def test_a_contest_finished_otherwise_has_nothing_to_post(self, user_db):
        # Such as one that the last member left.
        vc_id = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])

        await user_db.rated_vcs.finish_rated_vc(vc_id)

        assert await self.results_post(user_db, vc_id) == ResultsPost.DONE
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == []

    async def test_a_post_that_starts_keeps_its_channel_and_parts(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])
        await user_db.rated_vcs.record_rated_vc_results(vc_id, {2001: 10}, post=True)

        await user_db.rated_vcs.start_rated_vc_results_post(
            vc_id, 1_200_000_000_000_000_001, '[]'
        )

        vc = await user_db.rated_vcs.get_rated_vc(vc_id)
        assert (vc.results_post, vc.results_channel_id, vc.results_parts) == (
            ResultsPost.STARTED,
            1200000000000000001,
            '[]',
        )
        assert await user_db.rated_vcs.get_unposted_rated_vc_ids() == [vc_id]

    async def test_the_standings_message_is_kept(self, user_db):
        vc_id = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [2001])

        await user_db.rated_vcs.set_rated_vc_standings_message(
            vc_id, 1_500_000_000_000_000_001
        )

        vc = await user_db.rated_vcs.get_rated_vc(vc_id)
        assert vc.standings_message_id == 1500000000000000001

    async def test_the_results_give_each_rating_before_and_after(self, user_db):
        await user_db.handles.set_handle(1, 1001, 'alice')
        await user_db.handles.set_handle(2, 1002, 'bob')  # in another server only
        first = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 1001, [1])
        await user_db.rated_vcs.record_rated_vc_results(first, {1: 100})
        vc_id = await user_db.rated_vcs.create_rated_vc(43, 2.0, 3.0, 1001, [1, 2, 3])
        await user_db.rated_vcs.record_rated_vc_results(vc_id, {1: -40, 2: 20, 3: None})
        # A later contest, finished since, changes nothing.
        later = await user_db.rated_vcs.create_rated_vc(44, 4.0, 5.0, 1001, [1, 2])
        await user_db.rated_vcs.record_rated_vc_results(later, {1: 7, 2: 7})

        rows = await user_db.rated_vcs.get_rated_vc_results(vc_id)

        # Member 3 took no part, and has no rating from it.
        assert [tuple(row) for row in rows] == [
            (1, 'alice', 1560, 1600),
            (2, None, 1520, None),
        ]


class TestBotRoles:
    async def test_a_server_keeps_a_role_for_each_purpose(self, user_db):
        await user_db.set_bot_role(1, 'rank:expert', 11)
        await user_db.set_bot_role(1, 'ping:duel', 12)
        await user_db.set_bot_role(2, 'rank:expert', 21)
        await user_db.set_bot_role(1, 'rank:expert', 13)  # chosen again

        assert await user_db.get_bot_roles(1) == {'rank:expert': 13, 'ping:duel': 12}
        assert await user_db.get_bot_roles(2) == {'rank:expert': 21}

        assert await user_db.clear_bot_role(1, 'rank:expert') == 1
        assert await user_db.clear_bot_role(1, 'rank:expert') == 0
        assert await user_db.get_bot_roles(1) == {'ping:duel': 12}

    async def test_adopting_keeps_the_first_choice(self, user_db):
        assert await user_db.adopt_bot_role(1, 'rank:expert', 11) == 11
        assert await user_db.adopt_bot_role(1, 'rank:expert', 12) == 11
        assert await user_db.get_bot_roles(1) == {'rank:expert': 11}


class TestTrustReferrals:
    async def refer(self, user_db, target, *, at, referrer=1, guild=10, cap=3):
        return await user_db.referrals.claim_referral(
            guild, referrer, target, now=at, cap=cap
        )

    async def test_the_fourth_in_24_hours_is_refused(self, user_db):
        for target, at in ((2, 100.0), (3, 200.0), (4, 300.0)):
            claim = await self.refer(user_db, target, at=at)
            assert claim.referral_id is not None
            assert claim.free_at is None

        refused = await self.refer(user_db, 5, at=400.0)

        # A place comes free when the first of the three turns 24 hours old.
        assert refused.referral_id is None
        assert refused.free_at == 100.0 + REFERRAL_WINDOW
        assert [r.target_id for r in await user_db.referrals.referrals_by(10, 1)] == [
            4,
            3,
            2,
        ]

    async def test_one_older_than_24_hours_no_longer_counts(self, user_db):
        for target, at in ((2, 100.0), (3, 200.0), (4, 300.0)):
            await self.refer(user_db, target, at=at)

        assert (await self.refer(user_db, 5, at=100.0 + REFERRAL_WINDOW)).referral_id
        assert (
            await self.refer(user_db, 6, at=100.0 + REFERRAL_WINDOW)
        ).referral_id is None

    async def test_the_limit_is_for_each_referrer_in_each_server(self, user_db):
        for target in (2, 3, 4):
            await self.refer(user_db, target, at=100.0)

        assert (await self.refer(user_db, 5, at=101.0, referrer=9)).referral_id
        assert (await self.refer(user_db, 5, at=101.0, guild=20)).referral_id
        assert (await self.refer(user_db, 5, at=101.0)).referral_id is None

    async def test_the_window_is_24_hours(self, user_db):
        hour = 60 * 60
        for target in (2, 3, 4):
            await self.refer(user_db, target, at=0.0)

        # Still counted 23 hours on; no longer just after 24.
        assert (await self.refer(user_db, 5, at=23.0 * hour)).referral_id is None
        assert (await self.refer(user_db, 5, at=24.0 * hour + 1)).referral_id

    async def test_a_place_comes_free_by_the_last_three(self, user_db):
        # Made five while a moderator, then no longer one.
        for target, at in ((2, 100.0), (3, 200.0), (4, 300.0), (5, 400.0), (6, 500.0)):
            await self.refer(user_db, target, at=at, cap=None)

        refused = await self.refer(user_db, 7, at=600.0)

        # The third newest turns 24 hours old first, among the last three.
        assert refused.free_at == 300.0 + REFERRAL_WINDOW

    async def test_no_cap_is_no_limit(self, user_db):
        for target in range(2, 12):
            claim = await self.refer(user_db, target, at=100.0, cap=None)
            assert claim.referral_id is not None
        assert len(await user_db.referrals.referrals_by(10, 1)) == 10

    async def test_a_dropped_referral_frees_its_place(self, user_db):
        await self.refer(user_db, 2, at=100.0)
        await self.refer(user_db, 3, at=101.0)
        last = await self.refer(user_db, 4, at=102.0)

        await user_db.referrals.drop_referral(last.referral_id)

        assert (await self.refer(user_db, 5, at=103.0)).referral_id is not None
        assert [r.target_id for r in await user_db.referrals.referrals_by(10, 1)] == [
            5,
            3,
            2,
        ]

    async def test_two_at_once_cant_both_take_the_last_place(self, user_db):
        await self.refer(user_db, 2, at=100.0)
        await self.refer(user_db, 3, at=101.0)

        claims = await asyncio.gather(
            self.refer(user_db, 4, at=102.0), self.refer(user_db, 5, at=102.0)
        )

        assert sorted(claim.referral_id is None for claim in claims) == [False, True]
        assert len(await user_db.referrals.referrals_by(10, 1)) == 3

    async def test_who_made_a_member_trusted_newest_first(self, user_db):
        await self.refer(user_db, 5, at=100.0, referrer=1)
        await self.refer(user_db, 5, at=300.0, referrer=2)
        await self.refer(user_db, 5, at=200.0, referrer=3, guild=20)
        await self.refer(user_db, 6, at=400.0, referrer=1)

        assert await user_db.referrals.referrals_of(10, 5) == [
            Referral(2, 5, 300.0),
            Referral(1, 5, 100.0),
        ]
        assert await user_db.referrals.referrals_of(20, 5) == [Referral(3, 5, 200.0)]
        assert await user_db.referrals.referrals_by(10, 1) == [
            Referral(1, 6, 400.0),
            Referral(1, 5, 100.0),
        ]
        assert await user_db.referrals.referrals_of(10, 1) == []


class TestHandleRace:
    async def test_two_members_linking_one_handle_at_once(self, user_db):
        results = await asyncio.gather(
            user_db.handles.set_handle(1, 10, 'tourist'),
            user_db.handles.set_handle(2, 10, 'tourist'),
            return_exceptions=True,
        )
        assert results[0] == 1
        assert isinstance(results[1], UniqueConstraintFailed)
        assert results[1].handle == 'tourist'
        assert await user_db.handles.get_user_id('tourist', 10) == 1

    async def test_switching_to_a_taken_handle_keeps_both_links(self, user_db):
        await user_db.handles.set_handle(1, 10, 'tourist')
        await user_db.handles.set_handle(2, 10, 'jiangly')
        with pytest.raises(UniqueConstraintFailed):
            await user_db.handles.set_handle(2, 10, 'tourist')
        assert await user_db.handles.get_handle(1, 10) == 'tourist'
        assert await user_db.handles.get_handle(2, 10) == 'jiangly'

    async def test_a_member_may_link_their_own_handle_again(self, user_db):
        await user_db.handles.set_handle(1, 10, 'tourist')
        await user_db.handles.set_inactive([(10, 1)])
        assert await user_db.handles.set_handle(1, 10, 'tourist') == 1
        assert await user_db.handles.get_handles_for_guild(10) == [(1, 'tourist')]


class TestUpsertsKeepOneRow:
    @pytest.mark.parametrize(
        ('write', 'query', 'expected'),
        [
            (
                lambda db, n: db.reminders.set_reminder_settings(1, n, n + 1, f'[{n}]'),
                'SELECT * FROM reminder',
                (1, 2, 3, '[2]'),
            ),
            (
                lambda db, n: db.rank_updates.set_rankup_channel(1, n),
                'SELECT * FROM rankup',
                (1, 2),
            ),
            (
                lambda db, n: db.rated_vcs.set_rated_vc_channel(1, n),
                'SELECT * FROM rated_vc_settings',
                (1, 2),
            ),
            (
                lambda db, n: db.set_access_settings(1, f'{{"v": {n}}}'),
                'SELECT * FROM access_settings',
                (1, '{"v": 2}'),
            ),
            (
                lambda db, n: db.starboard.add_starboard_emoji(1, 'star', n, n),
                'SELECT * FROM starboard_emoji_v1',
                (1, 'star', 2, 2),
            ),
            (
                lambda db, n: db.starboard.set_starboard_channel(1, 'star', n),
                'SELECT * FROM starboard_config_v1',
                (1, 'star', 2),
            ),
            (
                lambda db, n: db.rated_vcs.update_vc_rating(1, 2001, n),
                'SELECT vc_id, user_id, rating FROM rated_vc_users',
                (1, 2001, 2),
            ),
        ],
        ids=[
            'reminder',
            'rankup',
            'rated vc channel',
            'access settings',
            'starboard emoji',
            'starboard channel',
            'vc rating',
        ],
    )
    async def test_written_twice_one_row_with_the_new_values(
        self, user_db, write, query, expected
    ):
        await write(user_db, 1)
        await write(user_db, 2)
        assert await rows(user_db, query) == [expected]

    async def test_auto_role_update_counts_each_enabling(self, user_db):
        assert await user_db.rank_updates.enable_auto_role_update(1) == 1
        assert await user_db.rank_updates.enable_auto_role_update(1) == 1
        assert await rows(user_db, 'SELECT * FROM auto_role_update') == [(1,)]


class TestDummyUserDb:
    async def test_access_settings_need_the_database(self):
        dummy = DummyUserDbConn()
        with pytest.raises(DatabaseDisabledError):
            await dummy.get_all_access_settings()
        with pytest.raises(DatabaseDisabledError):
            await dummy.set_access_settings(1, '{}')

    def test_a_transaction_needs_the_database(self):
        with pytest.raises(DatabaseDisabledError):
            DummyUserDbConn().transaction()


async def insert_duel(user_db, challenger, challengee, status):
    """A duel written as a raw row, as anything but create_duel would."""
    result = await user_db.database.execute(
        'INSERT INTO duel (challenger, challengee, issue_time, problem_name,'
        ' contest_id, p_index, status, type) VALUES (?, ?, 0, ?, 1, ?, ?, ?)',
        (challenger, challengee, 'A', 'A', status, DuelType.OFFICIAL),
    )
    return result.lastrowid


async def insert_vc(user_db, status, *user_ids):
    """A rated vc and its members, written as raw rows."""
    result = await user_db.database.execute(
        'INSERT INTO rated_vcs (contest_id, start_time, finish_time, status,'
        ' guild_id) VALUES (1, 0, 1, ?, ?)',
        (status, 1001),
    )
    for user_id in user_ids:
        await user_db.database.execute(
            'INSERT INTO rated_vc_users (vc_id, user_id) VALUES (?, ?)',
            (result.lastrowid, user_id),
        )
    return result.lastrowid


class TestTheDatabaseAllowsOneActiveDuel:
    @pytest.mark.parametrize('active', [Duel.PENDING, Duel.ONGOING])
    @pytest.mark.parametrize(
        ('challenger', 'challengee'),
        [(1, 3), (3, 2), (2, 3), (3, 1), (2, 1)],
        ids=[
            'its challenger challenges',
            'its challengee is challenged',
            'its challengee challenges',
            'its challenger is challenged',
            'the same two',
        ],
    )
    async def test_a_second_active_duel_is_refused(
        self, user_db, active, challenger, challengee
    ):
        await insert_duel(user_db, 1, 2, active)
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.DUEL_BUSY):
            await insert_duel(user_db, challenger, challengee, Duel.PENDING)
        assert len(await rows(user_db, 'SELECT id FROM duel')) == 1

    @pytest.mark.parametrize(
        'ended', [Duel.DECLINED, Duel.WITHDRAWN, Duel.EXPIRED, Duel.COMPLETE]
    )
    async def test_a_duel_that_ended_doesnt_count(self, user_db, ended):
        await insert_duel(user_db, 1, 2, ended)
        await insert_duel(user_db, 2, 1, Duel.PENDING)
        # Nor is an ended one refused while its members are busy.
        await insert_duel(user_db, 1, 2, Duel.INVALID)
        assert len(await rows(user_db, 'SELECT id FROM duel')) == 3

    async def test_a_duel_made_active_again_is_refused_while_a_member_is_busy(
        self, user_db
    ):
        declined = await insert_duel(user_db, 1, 2, Duel.DECLINED)
        pending = await insert_duel(user_db, 2, 3, Duel.PENDING)
        revive = 'UPDATE duel SET status = ? WHERE id = ?'
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.DUEL_BUSY):
            await user_db.database.execute(revive, (Duel.PENDING, declined))
        await user_db.duels.cancel_duel(pending, Duel.WITHDRAWN)
        await user_db.database.execute(revive, (Duel.PENDING, declined))
        assert await user_db.duels.check_duel_challenge(1)

    async def test_a_busy_member_cant_be_put_in_an_active_duel(self, user_db):
        await insert_duel(user_db, 1, 2, Duel.PENDING)
        other = await insert_duel(user_db, 3, 4, Duel.ONGOING)
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.DUEL_BUSY):
            await user_db.database.execute(
                'UPDATE duel SET challengee = 2 WHERE id = ?', (other,)
            )
        # Its own members are no clash with itself.
        await user_db.database.execute(
            'UPDATE duel SET challengee = 5 WHERE id = ?', (other,)
        )
        assert await rows(
            user_db, 'SELECT challenger, challengee FROM duel WHERE id = ?', (other,)
        ) == [(3, 5)]

    async def test_a_refused_duel_names_the_busy_member_and_fails_cleanly(
        self, user_db, make_problem
    ):
        await open_duel(user_db, make_problem, 3, 2)

        async def change():
            with pytest.raises(DuelistBusyError) as busy:
                await open_duel(user_db, make_problem, 1, 2)
            assert busy.value.user_id == 2

        # The refused insert, then a check of each member until the busy one.
        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3


class TestTheDatabaseAllowsOneOngoingRatedVc:
    async def test_joining_another_ongoing_one_is_refused(self, user_db):
        await insert_vc(user_db, RatedVC.ONGOING, 2001)
        other = await insert_vc(user_db, RatedVC.ONGOING)
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.RATED_VC_BUSY):
            await user_db.database.execute(
                'INSERT INTO rated_vc_users (vc_id, user_id) VALUES (?, ?)',
                (other, 2001),
            )

    async def test_a_finished_one_doesnt_count(self, user_db):
        await insert_vc(user_db, RatedVC.FINISHED, 2001)
        await insert_vc(user_db, RatedVC.ONGOING, 2001)
        await insert_vc(user_db, RatedVC.FINISHED, 2001)
        assert len(await rows(user_db, 'SELECT user_id FROM rated_vc_users')) == 3

    async def test_a_members_rating_in_their_own_is_still_written(self, user_db):
        vc_id = await insert_vc(user_db, RatedVC.ONGOING, 2001)
        await user_db.rated_vcs.update_vc_rating(vc_id, 2001, 1600)  # an upsert
        assert await rows(user_db, 'SELECT rating FROM rated_vc_users') == [(1600,)]

    async def test_a_member_cant_be_moved_into_another_ongoing_one(self, user_db):
        await insert_vc(user_db, RatedVC.ONGOING, 2001)
        other = await insert_vc(user_db, RatedVC.ONGOING, 2002)
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.RATED_VC_BUSY):
            await user_db.database.execute(
                'UPDATE rated_vc_users SET user_id = 2001 WHERE vc_id = ?', (other,)
            )

    async def test_a_member_can_be_moved_into_an_ongoing_one_they_arent_in(
        self, user_db
    ):
        first = await insert_vc(user_db, RatedVC.ONGOING, 2001)
        second = await insert_vc(user_db, RatedVC.ONGOING)
        # Their own row, which is moved, is no clash with itself.
        await user_db.database.execute(
            'UPDATE rated_vc_users SET vc_id = ? WHERE vc_id = ?', (second, first)
        )
        assert await rows(user_db, 'SELECT vc_id, user_id FROM rated_vc_users') == [
            (second, 2001)
        ]

    async def test_a_finished_one_cant_be_reopened_while_a_member_is_busy(
        self, user_db
    ):
        finished = await insert_vc(user_db, RatedVC.FINISHED, 2001)
        ongoing = await insert_vc(user_db, RatedVC.ONGOING, 2001)
        reopen = 'UPDATE rated_vcs SET status = ? WHERE id = ?'
        with pytest.raises(sqlite3.IntegrityError, match=user_migrations.RATED_VC_BUSY):
            await user_db.database.execute(reopen, (RatedVC.ONGOING, finished))
        await user_db.rated_vcs.finish_rated_vc(ongoing)
        await user_db.database.execute(reopen, (RatedVC.ONGOING, finished))

    async def test_a_refused_one_names_the_busy_members_and_fails_cleanly(
        self, user_db
    ):
        first = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, [2002]
        )

        async def change():
            with pytest.raises(RatedVcBusyError) as busy:
                await user_db.rated_vcs.create_rated_vc(
                    43, 1000.0, 2000.0, 1001, [2001, 2002]
                )
            assert busy.value.user_ids == [2002]

        # The busy ones are found before anything is written.
        assert await fails_cleanly_at_every_statement(user_db.database, change) == 1
        assert await user_db.rated_vcs.get_ongoing_rated_vc_ids() == [first]


class TestAFileThatBreaksTheRuleAlready:
    """A file from before migration 3 may have a member in two active duels,
    or two ongoing rated vcs: its rows are left as they are, and can still be
    ended, but no new one joins them.
    """

    async def test_its_duels_and_vcs_still_work(self, tmp_path, make_problem):
        path = tmp_path / 'user.db'
        old = await Database.open(path, row_factory=namedtuple_factory)
        try:
            await migrate(old, user_migrations.MIGRATIONS[:2])
            for challenger, challengee, status in (
                (1, 2, Duel.PENDING),
                (1, 3, Duel.PENDING),
                (4, 1, Duel.ONGOING),
            ):
                await old.execute(
                    'INSERT INTO duel (challenger, challengee, issue_time,'
                    ' problem_name, contest_id, p_index, status, type)'
                    " VALUES (?, ?, 0, 'A', 1, 'A', ?, 1)",
                    (challenger, challengee, status),
                )
            for vc_id in (1, 2):
                await old.execute(
                    'INSERT INTO rated_vcs (id, contest_id, start_time,'
                    ' finish_time, status, guild_id) VALUES (?, 1, 0, 1, 0, 1009)',
                    (vc_id,),
                )
                await old.execute(
                    'INSERT INTO rated_vc_users (vc_id, user_id) VALUES (?, 2001)',
                    (vc_id,),
                )
        finally:
            await old.close()

        user_db = UserDbConn(str(path))
        await user_db.connect()
        try:
            assert await user_db.duels.start_duel(1, 100.0) == 1
            assert await user_db.duels.cancel_duel(2, Duel.WITHDRAWN) == 1
            assert await user_db.duels.invalidate_duel(3) == 1
            with pytest.raises(DuelistBusyError):
                await open_duel(user_db, make_problem, 5, 1)
            assert await user_db.duels.complete_duel(1, Winner.DRAW, 200.0) == 1
            assert await open_duel(user_db, make_problem, 5, 1)

            # A rating written into one of them, as an upsert.
            await user_db.rated_vcs.update_vc_rating(2, 2001, 1600)
            # From that rating: the latest vc's.
            assert await user_db.rated_vcs.record_rated_vc_results(1, {2001: 10}) == {
                2001: (1600, 1610)
            }
            assert await user_db.rated_vcs.leave_ongoing_rated_vc(2001, 1009) == 1
            await user_db.rated_vcs.finish_rated_vc(2)
        finally:
            await user_db.close()


class TestBatches:
    async def test_cf_users_are_cached_in_one_statement(self, user_db, make_user):
        users = [make_user(handle=f'user{n}', rating=n) for n in range(50)]

        async def change():
            await user_db.handles.cache_cf_users(users)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 1
        assert (await user_db.handles.fetch_cf_user('USER7')).rating == 7

    async def test_vc_results_take_as_many_statements_for_any_number_of_members(
        self, user_db
    ):
        members = [2000 + n for n in range(10)]
        old = await user_db.rated_vcs.create_rated_vc(41, 0.0, 1.0, 1001, members[:4])
        await user_db.rated_vcs.record_rated_vc_results(old, {2000: 100, 2001: -50})
        vc_id = await user_db.rated_vcs.create_rated_vc(
            42, 1000.0, 2000.0, 1001, members
        )
        deltas = {user_id: 10 for user_id in members} | {2009: None}

        async def change():
            await user_db.rated_vcs.record_rated_vc_results(vc_id, deltas)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 5
        ratings = dict(
            await rows(
                user_db,
                'SELECT user_id, rating FROM rated_vc_users WHERE vc_id = ?',
                (vc_id,),
            )
        )
        # Each from their latest rating: 2000 and 2001 had one.
        assert ratings == {2000: 1610, 2001: 1460} | {
            2000 + n: 1510 for n in range(2, 9)
        }

    async def test_vc_ratings_of_a_server_are_its_rated_linked_members(self, user_db):
        for user_id, handle in ((1, 'alice'), (2, 'bob'), (3, 'carol')):
            await user_db.handles.set_handle(user_id, 10, handle)
        await user_db.handles.set_handle(4, 20, 'dave')  # another server
        first = await user_db.rated_vcs.create_rated_vc(41, 0.0, 1.0, 10, [1, 2, 4])
        await user_db.rated_vcs.record_rated_vc_results(first, {1: 30, 2: None, 4: 5})
        second = await user_db.rated_vcs.create_rated_vc(42, 0.0, 1.0, 10, [1])
        await user_db.rated_vcs.record_rated_vc_results(second, {1: -10})

        ratings = await user_db.rated_vcs.get_vc_ratings_for_guild(10)

        assert ratings == [(1, 'alice', 1520)]

    async def test_ranked_duelists_have_completed_a_duel(self, user_db, make_problem):
        await user_db.handles.set_handle(1, 10, 'alice')
        for user_id in (1, 2, 3):
            await user_db.duels.register_duelist(user_id)
        duelid = await open_duel(user_db, make_problem, 1, 2)
        await user_db.duels.start_duel(duelid, 100.0)
        await user_db.duels.complete_duel(duelid, Winner.CHALLENGER, 200.0, 1, 2, 30)
        await open_duel(user_db, make_problem, 3, 4)  # pending: not completed

        ranked = await user_db.duels.get_ranked_duelists(10)

        assert ranked == [(1, 1530, 'alice'), (2, 1470, None)]

    async def test_a_handle_is_removed_whatever_its_case(self, user_db):
        await user_db.handles.set_handle(1, 10, 'Tourist')
        await user_db.handles.set_handle(2, 20, 'tourist')
        assert await user_db.handles.remove_handle('TOURIST', 10) == 1
        assert await user_db.handles.get_handle(1, 10) is None
        assert await user_db.handles.get_handle(2, 20) == 'tourist'
