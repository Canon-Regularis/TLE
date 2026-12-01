"""Component tests for tle.util.db.user_db_conn — async aiosqlite, mostly in memory."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing

import pytest

from tests.dbfaults import (
    InjectedFault,
    assert_no_open_transaction,
    fails_cleanly_at_every_statement,
    pause_at,
)
from tle.util.db.user_db_conn import (
    DatabaseDisabledError,
    Duel,
    DuelType,
    DuelistBusyError,
    DummyUserDbConn,
    Gitgud,
    RatedVC,
    RatedVcBusyError,
    UniqueConstraintFailed,
    UserDbConn,
    Winner,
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
        await user_db.set_handle(123, 'guild1', 'tourist')
        handle = await user_db.get_handle(123, 'guild1')
        assert handle == 'tourist'

    async def test_not_found(self, user_db):
        handle = await user_db.get_handle(999, 'guild1')
        assert handle is None

    async def test_update_same_user(self, user_db):
        await user_db.set_handle(123, 'guild1', 'tourist')
        await user_db.set_handle(123, 'guild1', 'Petr')
        handle = await user_db.get_handle(123, 'guild1')
        assert handle == 'Petr'

    async def test_duplicate_raises(self, user_db):
        await user_db.set_handle(123, 'guild1', 'tourist')
        with pytest.raises(UniqueConstraintFailed):
            await user_db.set_handle(456, 'guild1', 'tourist')

    async def test_remove(self, user_db):
        await user_db.set_handle(123, 'guild1', 'tourist')
        rc = await user_db.remove_handle('tourist', 'guild1')
        assert rc == 1
        handle = await user_db.get_handle(123, 'guild1')
        assert handle is None

    async def test_remove_case_insensitive(self, user_db):
        await user_db.set_handle(123, 'guild1', 'Tourist')
        rc = await user_db.remove_handle('TOURIST', 'guild1')
        assert rc == 1

    async def test_get_handles_for_guild(self, user_db):
        await user_db.set_handle(1, 'guild1', 'alice')
        await user_db.set_handle(2, 'guild1', 'bob')
        await user_db.set_handle(3, 'guild2', 'charlie')
        handles = await user_db.get_handles_for_guild('guild1')
        handle_map = dict(handles)
        assert handle_map[1] == 'alice'
        assert handle_map[2] == 'bob'
        assert 3 not in handle_map

    async def test_get_user_id(self, user_db):
        await user_db.set_handle(123, 'guild1', 'Tourist')
        user_id = await user_db.get_user_id('tourist', 'guild1')
        assert user_id == 123

    async def test_get_user_id_not_found(self, user_db):
        user_id = await user_db.get_user_id('nonexistent', 'guild1')
        assert user_id is None


class TestHandleStatus:
    async def test_set_inactive(self, user_db):
        await user_db.set_handle(1, 'guild1', 'alice')
        await user_db.set_inactive([('guild1', 1)])
        handles = await user_db.get_handles_for_guild('guild1')
        assert len(handles) == 0

    async def test_update_status(self, user_db):
        await user_db.set_handle(1, 'guild1', 'alice')
        await user_db.set_handle(2, 'guild1', 'bob')
        await user_db.set_inactive([('guild1', 1), ('guild1', 2)])
        rc = await user_db.update_status('guild1', [1])
        assert rc == 1
        handles = await user_db.get_handles_for_guild('guild1')
        assert len(handles) == 1

    async def test_mark_active_members(self, user_db):
        await user_db.set_handle(1, 'guild1', 'alice')
        await user_db.set_handle(2, 'guild1', 'bob')
        await user_db.set_handle(3, 'guild2', 'carol')
        rc = await user_db.mark_active_members('guild1', [2, 4])
        assert rc == 1
        assert await user_db.get_handles_for_guild('guild1') == [(2, 'bob')]
        assert await user_db.get_handles_for_guild('guild2') == [(3, 'carol')]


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
        await user_db.cache_cf_user(user_tuple)
        fetched = await user_db.fetch_cf_user('Tourist')
        assert fetched is not None
        assert fetched.handle == 'Tourist'
        assert fetched.rating == 3800

    async def test_not_found(self, user_db):
        fetched = await user_db.fetch_cf_user('nonexistent')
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
        await user_db.cache_cf_user(user_tuple)
        fetched = await user_db.fetch_cf_user('tourist')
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
        await user_db.cache_cf_user(user_tuple)
        fetched = await user_db.fetch_cf_user('test')
        assert fetched.titlePhoto.startswith('https:')


class TestChallenge:
    async def test_new_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        rc = await user_db.new_challenge('user1', 1000.0, prob, 100)
        assert rc == 1

    async def test_check_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.new_challenge('user1', 1000.0, prob, 100)
        result = await user_db.check_challenge('user1')
        assert result is not None
        c_id, issue_time, name, contest_id, p_index, delta = result
        assert name == 'Test Problem'
        assert delta == 100

    async def test_check_challenge_none(self, user_db):
        result = await user_db.check_challenge('nonexistent')
        assert result is None

    async def test_double_challenge_fails(self, user_db, make_problem):
        prob = make_problem(name='Problem 1', contestId=1, index='A')
        rc1 = await user_db.new_challenge('user1', 1000.0, prob, 100)
        assert rc1 == 1
        prob2 = make_problem(name='Problem 2', contestId=2, index='B')
        rc2 = await user_db.new_challenge('user1', 2000.0, prob2, 200)
        assert rc2 == 0

    async def test_complete_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.new_challenge('user1', 1000.0, prob, 100)
        result = await user_db.check_challenge('user1')
        c_id = result[0]
        rc = await user_db.complete_challenge('user1', c_id, 2000.0, 100)
        assert rc == 1
        # After completion, no active challenge
        result = await user_db.check_challenge('user1')
        assert result is None or result[0] is None

    async def test_skip_challenge(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.new_challenge('user1', 1000.0, prob, 100)
        result = await user_db.check_challenge('user1')
        c_id = result[0]
        rc = await user_db.skip_challenge('user1', c_id, Gitgud.NOGUD)
        assert rc == 1

    async def test_get_gudgitters(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.new_challenge('user1', 1000.0, prob, 100)
        gudgitters = await user_db.get_gudgitters()
        assert len(gudgitters) >= 1

    async def test_gitlog(self, user_db, make_problem):
        prob = make_problem(name='Test Problem', contestId=1, index='A')
        await user_db.new_challenge('user1', 1000.0, prob, 100)
        result = await user_db.check_challenge('user1')
        c_id = result[0]
        await user_db.complete_challenge('user1', c_id, 2000.0, 100)
        log = await user_db.gitlog('user1')
        assert len(log) >= 1


class TestDuel:
    async def test_register_and_is_duelist(self, user_db):
        await user_db.register_duelist(1)
        result = await user_db.is_duelist(1)
        assert result is not None

    async def test_is_not_duelist(self, user_db):
        result = await user_db.is_duelist(999)
        assert result is None

    async def test_create_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        assert duel_id is not None
        assert duel_id > 0

    async def test_check_duel_challenge(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        result = await user_db.check_duel_challenge(1)
        assert result is not None

    async def test_check_duel_accept(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        result = await user_db.check_duel_accept(2)
        assert result is not None

    async def test_check_duel_decline(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        result = await user_db.check_duel_decline(2)
        assert result is not None

    async def test_check_duel_withdraw(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        result = await user_db.check_duel_withdraw(1)
        assert result is not None

    async def test_start_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        rc = await user_db.start_duel(duel_id, 2000.0)
        assert rc == 1

    async def test_cancel_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        rc = await user_db.cancel_duel(duel_id, Duel.DECLINED)
        assert rc == 1

    async def test_complete_duel_challenger_wins(self, user_db, make_problem):
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        rc = await user_db.complete_duel(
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
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        rc = await user_db.complete_duel(
            duel_id,
            Winner.DRAW,
            3000.0,
            dtype=DuelType.UNOFFICIAL,
        )
        assert rc == 1

    async def test_invalidate_duel(self, user_db, make_problem):
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        rc = await user_db.invalidate_duel(duel_id)
        assert rc == 1

    async def test_get_duel_rating(self, user_db):
        await user_db.register_duelist(1)
        rating = await user_db.get_duel_rating(1)
        assert rating == 1500

    async def test_update_duel_rating(self, user_db):
        await user_db.register_duelist(1)
        async with user_db.transaction():
            await user_db.update_duel_rating(1, 50)
        rating = await user_db.get_duel_rating(1)
        assert rating == 1550

    async def test_get_duels(self, user_db, make_problem):
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        await user_db.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        duels = await user_db.get_duels(1)
        assert len(duels) == 1

    async def test_get_duel_wins(self, user_db, make_problem):
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        await user_db.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        wins = await user_db.get_duel_wins(1)
        assert len(wins) == 1

    async def test_get_recent_duels(self, user_db, make_problem):
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        await user_db.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        recent = await user_db.get_recent_duels()
        assert len(recent) >= 1

    async def test_get_num_duel_completed(self, user_db, make_problem):
        await user_db.register_duelist(1)
        await user_db.register_duelist(2)
        prob = make_problem(name='Duel Problem', contestId=1, index='A')
        duel_id = await user_db.create_duel(1, 2, 1000.0, prob, DuelType.OFFICIAL)
        await user_db.start_duel(duel_id, 2000.0)
        await user_db.complete_duel(
            duel_id,
            Winner.CHALLENGER,
            3000.0,
            winner_id=1,
            loser_id=2,
            delta=50,
            dtype=DuelType.OFFICIAL,
        )
        count = await user_db.get_num_duel_completed(1)
        assert count == 1


class TestReminder:
    async def test_set_and_get(self, user_db):
        await user_db.set_reminder_settings('guild1', 'chan1', 'role1', '15')
        result = await user_db.get_reminder_settings('guild1')
        assert result is not None
        assert result[0] == 'chan1'
        assert result[1] == 'role1'

    async def test_not_found(self, user_db):
        result = await user_db.get_reminder_settings('nonexistent')
        assert result is None

    async def test_clear(self, user_db):
        await user_db.set_reminder_settings('guild1', 'chan1', 'role1', '15')
        await user_db.clear_reminder_settings('guild1')
        result = await user_db.get_reminder_settings('guild1')
        assert result is None


class TestRankup:
    async def test_set_and_get(self, user_db):
        await user_db.set_rankup_channel('guild1', '123456')
        channel_id = await user_db.get_rankup_channel('guild1')
        assert channel_id == 123456

    async def test_not_found(self, user_db):
        channel_id = await user_db.get_rankup_channel('nonexistent')
        assert channel_id is None

    async def test_clear(self, user_db):
        await user_db.set_rankup_channel('guild1', '123456')
        rc = await user_db.clear_rankup_channel('guild1')
        assert rc == 1
        channel_id = await user_db.get_rankup_channel('guild1')
        assert channel_id is None


class TestAutoRoleUpdate:
    async def test_enable_and_check(self, user_db):
        await user_db.enable_auto_role_update('guild1')
        assert await user_db.has_auto_role_update_enabled('guild1') is True

    async def test_not_enabled(self, user_db):
        assert await user_db.has_auto_role_update_enabled('guild1') is False

    async def test_disable(self, user_db):
        await user_db.enable_auto_role_update('guild1')
        await user_db.disable_auto_role_update('guild1')
        assert await user_db.has_auto_role_update_enabled('guild1') is False


class TestRatedVC:
    async def test_create_and_get(self, user_db):
        vc_id = await user_db.create_rated_vc(
            42, 1000.0, 2000.0, 'guild1', ['u1', 'u2']
        )
        vc = await user_db.get_rated_vc(vc_id)
        assert vc is not None
        assert vc.contest_id == 42

    async def test_ongoing_ids(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        ids = await user_db.get_ongoing_rated_vc_ids()
        assert vc_id in ids

    async def test_finish(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        await user_db.finish_rated_vc(vc_id)
        ids = await user_db.get_ongoing_rated_vc_ids()
        assert vc_id not in ids

    async def test_user_ids(self, user_db):
        vc_id = await user_db.create_rated_vc(
            42, 1000.0, 2000.0, 'guild1', ['u1', 'u2']
        )
        user_ids = await user_db.get_rated_vc_user_ids(vc_id)
        assert set(user_ids) == {'u1', 'u2'}

    async def test_vc_rating_update_and_get(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        await user_db.update_vc_rating(vc_id, 'u1', 1600)
        rating = await user_db.get_vc_rating('u1')
        assert rating == 1600

    async def test_vc_rating_default(self, user_db):
        rating = await user_db.get_vc_rating('nonexistent', default_if_not_exist=True)
        assert rating == 1500

    async def test_vc_rating_no_default(self, user_db):
        rating = await user_db.get_vc_rating('nonexistent', default_if_not_exist=False)
        assert rating is None

    async def test_vc_rating_history(self, user_db):
        vc_id1 = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        await user_db.update_vc_rating(vc_id1, 'u1', 1600)
        await user_db.finish_rated_vc(vc_id1)
        vc_id2 = await user_db.create_rated_vc(43, 3000.0, 4000.0, 'guild1', ['u1'])
        await user_db.update_vc_rating(vc_id2, 'u1', 1700)
        history = await user_db.get_vc_rating_history('u1')
        assert len(history) == 2

    async def test_channel_settings(self, user_db):
        await user_db.set_rated_vc_channel('guild1', '123456')
        channel = await user_db.get_rated_vc_channel('guild1')
        assert channel == 123456

    async def test_leave_the_ongoing_one(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        assert await user_db.leave_ongoing_rated_vc('u1') == 1
        assert await user_db.get_rated_vc_user_ids(vc_id) == []


class TestStarboard:
    async def test_add_and_get_emoji(self, user_db):
        await user_db.add_starboard_emoji('guild1', 'star', 5, 0xFFAA10)
        await user_db.set_starboard_channel('guild1', 'star', '123456')
        entry = await user_db.get_starboard_entry('guild1', 'star')
        assert entry is not None
        channel_id, threshold, color = entry
        assert channel_id == 123456
        assert threshold == 5

    async def test_not_found(self, user_db):
        entry = await user_db.get_starboard_entry('guild1', 'nonexistent')
        assert entry is None

    async def test_a_channel_without_the_emoji_is_no_entry(self, user_db):
        # /starboard here before /starboard add, or after /starboard delete:
        # the listener asks at every reaction, which must not raise.
        await user_db.set_starboard_channel('guild1', 'star', '123456')
        entry = await user_db.get_starboard_entry('guild1', 'star')
        assert entry is None

    async def test_delete_emoji(self, user_db):
        await user_db.add_starboard_emoji('guild1', 'star', 5, 0xFFAA10)
        await user_db.set_starboard_channel('guild1', 'star', '123')
        await user_db.set_starboard_channel('guild1', 'heart', '123')
        assert await user_db.delete_starboard_emoji('guild1', 'star') is True
        assert await user_db.get_starboard_emojis('guild1') == ['heart']
        assert await user_db.delete_starboard_emoji('guild1', 'star') is False

    async def test_update_threshold(self, user_db):
        await user_db.add_starboard_emoji('guild1', 'star', 5, 0xFFAA10)
        rc = await user_db.update_starboard_threshold('guild1', 'star', 10)
        assert rc == 1

    async def test_update_color(self, user_db):
        await user_db.add_starboard_emoji('guild1', 'star', 5, 0xFFAA10)
        rc = await user_db.update_starboard_color('guild1', 'star', 0xFF0000)
        assert rc == 1

    async def test_message_add_and_exists(self, user_db):
        await user_db.add_starboard_message('orig1', 'star1', 'guild1', 'star')
        exists = await user_db.check_exists_starboard_message('orig1', 'star')
        assert exists is True

    async def test_message_not_exists(self, user_db):
        exists = await user_db.check_exists_starboard_message('nonexistent', 'star')
        assert exists is False

    async def test_remove_message_by_original(self, user_db):
        await user_db.add_starboard_message('orig1', 'star1', 'guild1', 'star')
        rc = await user_db.remove_starboard_message(
            original_msg_id='orig1', emoji='star'
        )
        assert rc == 1

    async def test_a_repost_keeps_its_channel(self, user_db):
        await user_db.add_starboard_message('11', '12', 'guild1', 'star', '13')
        await user_db.add_starboard_message('11', '14', 'guild1', 'heart')
        reposts = await user_db.get_starboard_reposts(11)
        assert sorted(reposts) == [('heart', 14, None), ('star', 12, 13)]
        assert await user_db.get_starboard_reposts(99) == []

    async def test_reposts_made_before_their_channel_was_kept_stay(self, user_db):
        # The table as it was: no channel column. Starting adds it.
        await user_db.database.execute('DROP TABLE starboard_message_v1')
        await user_db.database.execute(
            'CREATE TABLE starboard_message_v1 (original_msg_id TEXT, '
            'starboard_msg_id TEXT, guild_id TEXT, emoji TEXT, '
            'PRIMARY KEY (original_msg_id, emoji))'
        )
        await user_db.database.execute(
            "INSERT INTO starboard_message_v1 VALUES ('11', '12', 'guild1', 'star')"
        )
        await user_db.create_tables()
        await user_db.create_tables()  # and again, as at every start
        assert await user_db.get_starboard_reposts(11) == [('star', 12, None)]
        await user_db.add_starboard_message('21', '22', 'guild1', 'star', '23')
        assert await user_db.get_starboard_reposts(21) == [('star', 22, 23)]

    async def test_deleting_a_message_deletes_its_reposts_until_switched_off(
        self, user_db
    ):
        assert await user_db.get_starboard_follow_deletes(1)
        await user_db.set_starboard_follow_deletes(1, False)
        assert not await user_db.get_starboard_follow_deletes(1)
        assert await user_db.get_starboard_follow_deletes(2)
        await user_db.set_starboard_follow_deletes(1, True)
        assert await user_db.get_starboard_follow_deletes(1)

    async def test_the_server_s_emojis_are_those_added_or_with_a_channel(self, user_db):
        await user_db.add_starboard_emoji('1', 'star', 5, 0)
        await user_db.set_starboard_channel('1', 'star', '9')
        await user_db.set_starboard_channel('1', 'heart', '9')
        await user_db.add_starboard_emoji('2', 'fire', 5, 0)
        assert await user_db.get_starboard_emojis(1) == ['heart', 'star']
        assert await user_db.get_starboard_emojis(3) == []

    async def test_a_repost_leads_to_its_original(self, user_db):
        await user_db.add_starboard_message('11', '12', 'guild1', 'star', '13')
        assert await user_db.get_starboard_original(12) == (11, 'star')
        assert await user_db.get_starboard_original(11) is None

    async def test_remove_message_by_starboard_id(self, user_db):
        await user_db.add_starboard_message('orig1', 'star1', 'guild1', 'star')
        rc = await user_db.remove_starboard_message(starboard_msg_id='star1')
        assert rc == 1

    async def test_clear_channel(self, user_db):
        await user_db.set_starboard_channel('guild1', 'star', '123456')
        rc = await user_db.clear_starboard_channel('guild1', 'star')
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
        assert columns == [('guild_id', 'TEXT', 0, 1), ('settings', 'TEXT', 1, 0)]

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

    async def test_guild_id_stored_as_decimal_text(self, user_db):
        # As in the other tables, so a hand-written query finds the row.
        await user_db.set_access_settings(2**63 - 1, '{}')
        row = await user_db.database.fetchone(
            'SELECT guild_id, typeof(guild_id) AS kind FROM access_settings'
        )
        assert (row.guild_id, row.kind) == ('9223372036854775807', 'text')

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
            assert committed_access_rows(path) == [('5', '{"version": 1}')]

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
        # A database from before access settings: every other table, with its data.
        path = tmp_path / 'user.db'
        async with opened(path) as db:
            await db.set_handle(1, 2, 'tourist')
            await db.database.execute('DROP TABLE access_settings')
        async with opened(path) as db:
            assert await db.get_all_access_settings() == []
            assert await db.get_handle(1, 2) == 'tourist'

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

    @pytest.mark.parametrize(
        ('guild_id', 'settings'),
        [
            ('guild1', '{}'),
            (' 1', '{}'),
            ('01', '{}'),
            ('+1', '{}'),
            ('1.0', '{}'),
            (None, '{}'),
            ('1', b'{}'),
        ],
    )
    async def test_a_row_it_cannot_have_written_fails_the_read(
        self, user_db, guild_id, settings
    ):
        # Only hand edits make these; skipping one could drop a server's limits.
        await user_db.set_access_settings(2, '{}')
        await user_db.database.execute(
            'INSERT INTO access_settings (guild_id, settings) VALUES (?, ?)',
            (guild_id, settings),
        )
        with pytest.raises(ValueError, match='access_settings'):
            await user_db.get_all_access_settings()


# Every change of several statements is atomic


async def rows(user_db, query, params=()):
    return [tuple(row) for row in await user_db.database.fetchall(query, params)]


async def open_duel(user_db, make_problem, challenger, challengee):
    return await user_db.create_duel(
        challenger, challengee, 1000.0, make_problem(), DuelType.OFFICIAL
    )


class TestFailureLeavesNoTrace:
    async def test_new_challenge(self, user_db, make_problem):
        async def change():
            await user_db.new_challenge('user1', 1000.0, make_problem(), 100)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 4
        assert (await user_db.check_challenge('user1'))[2] == make_problem().name

    @pytest.mark.parametrize('end', ['complete', 'skip'])
    async def test_ending_a_challenge(self, user_db, make_problem, end):
        await user_db.new_challenge('user1', 1000.0, make_problem(), 100)
        (challenge_id, *_) = await user_db.check_challenge('user1')

        async def change():
            if end == 'complete':
                await user_db.complete_challenge('user1', challenge_id, 2000.0, 100)
            else:
                await user_db.skip_challenge('user1', challenge_id, Gitgud.NOGUD)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await user_db.check_challenge('user1') is None

    async def test_create_duel(self, user_db, make_problem):
        async def change():
            await open_duel(user_db, make_problem, 1, 2)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await user_db.check_duel_challenge(2)

    async def test_complete_duel(self, user_db, make_problem):
        for user_id in (1, 2):
            await user_db.register_duelist(user_id)
        duelid = await open_duel(user_db, make_problem, 1, 2)
        await user_db.start_duel(duelid, 1500.0)

        async def change():
            await user_db.complete_duel(duelid, Winner.CHALLENGER, 2000.0, 1, 2, 20)

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await rows(user_db, 'SELECT user_id, rating FROM duelist') == [
            (1, 1520),
            (2, 1480),
        ]

    async def test_create_rated_vc(self, user_db):
        async def change():
            await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1', 'u2'])

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 3
        assert await rows(user_db, 'SELECT user_id FROM rated_vc_users') == [
            ('u1',),
            ('u2',),
        ]

    async def test_record_rated_vc_results(self, user_db):
        vc_id = await user_db.create_rated_vc(
            42, 1000.0, 2000.0, 'guild1', ['u1', 'u2']
        )

        async def change():
            await user_db.record_rated_vc_results(vc_id, {'u1': 50, 'u2': None})

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 6
        assert await rows(user_db, 'SELECT user_id, rating FROM rated_vc_users') == [
            ('u1', 1550)
        ]
        assert await user_db.get_ongoing_rated_vc_ids() == []

    async def test_mark_active_members(self, user_db):
        await user_db.set_handle(1, 10, 'alice')
        await user_db.set_handle(2, 10, 'bob')
        await user_db.set_inactive([('10', '2')])

        async def change():
            await user_db.mark_active_members(10, [2])

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 2
        assert await user_db.get_handles_for_guild(10) == [(2, 'bob')]

    async def test_delete_starboard_emoji(self, user_db):
        await user_db.add_starboard_emoji('guild1', 'star', 5, 0xFFAA10)
        await user_db.set_starboard_channel('guild1', 'star', '123')

        async def change():
            await user_db.delete_starboard_emoji('guild1', 'star')

        assert await fails_cleanly_at_every_statement(user_db.database, change) == 2
        assert await user_db.get_starboard_emojis('guild1') == []

    async def test_create_tables_with_the_migration(self, user_db):
        # A database from before: the old starboard tables, and no access
        # settings.
        execute = user_db.database.execute
        await execute('CREATE TABLE starboard (guild_id TEXT, channel_id TEXT)')
        await execute("INSERT INTO starboard VALUES ('guild1', '123')")
        await execute(
            'CREATE TABLE starboard_message'
            ' (original_msg_id TEXT, starboard_msg_id TEXT, guild_id TEXT)'
        )
        await execute("INSERT INTO starboard_message VALUES ('11', '12', 'guild1')")
        await execute('DROP TABLE access_settings')

        statements = await fails_cleanly_at_every_statement(
            user_db.database, user_db.create_tables
        )

        assert statements > 20
        assert await user_db.get_starboard_reposts(11) != []
        assert await user_db.get_all_access_settings() == []


class TestWritersInterleaved:
    async def test_a_refused_cancel_never_undoes_a_duel_being_created(
        self, user_db, make_problem
    ):
        # It used to roll back the shared connection, and with it the new duel,
        # whose challenge was then posted.
        async with pause_at(user_db.database, 'INSERT INTO duel', after=True) as pause:
            creating = asyncio.create_task(open_duel(user_db, make_problem, 1, 2))
            await pause.reached.wait()
            cancelling = asyncio.create_task(user_db.cancel_duel(999, Duel.DECLINED))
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
                user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1', 'u2'])
            )
            await pause.reached.wait()
            cancelling = asyncio.create_task(user_db.cancel_duel(999, Duel.DECLINED))
            pause.release.set()
            vc_id = await creating
            assert await cancelling == 0
        assert await user_db.get_rated_vc_user_ids(vc_id) == ['u1', 'u2']

    async def test_a_cancel_never_commits_half_of_a_failed_create(
        self, user_db, make_problem
    ):
        duelid = await open_duel(user_db, make_problem, 1, 2)
        async with pause_at(user_db.database, 'INSERT INTO rated_vc_users') as pause:
            creating = asyncio.create_task(
                user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
            )
            await pause.reached.wait()
            cancelling = asyncio.create_task(user_db.cancel_duel(duelid, Duel.DECLINED))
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
        # The first is held right after its check, before it stores its duel:
        # the second may not check meanwhile.
        alice, bob, carol = 1, 2, 3
        async with pause_at(
            user_db.database, 'SELECT id FROM duel', after=True
        ) as pause:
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
                user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1', 'u2'])
            )
            await pause.reached.wait()
            second = asyncio.create_task(
                user_db.create_rated_vc(43, 1000.0, 2000.0, 'guild1', ['u2', 'u3'])
            )
            await asyncio.sleep(0.02)
            pause.release.set()
            vc_id = await first
            with pytest.raises(RatedVcBusyError) as busy:
                await second
        assert busy.value.user_ids == ['u2']
        assert await user_db.get_ongoing_rated_vc_ids() == [vc_id]

    async def test_a_member_taken_out_while_a_vc_finishes_stays_out(self, user_db):
        # The finish reckons its results from the members it read before
        # asking Codeforces; one taken out meanwhile is neither rated nor put
        # back.
        vc_id = await user_db.create_rated_vc(
            42, 1000.0, 2000.0, 'guild1', ['u1', 'u2']
        )
        deltas = {'u1': 10, 'u2': 20}
        assert await user_db.leave_ongoing_rated_vc('u2') == 1

        changes = await user_db.record_rated_vc_results(vc_id, deltas)

        assert changes == {'u1': (1500, 1510)}
        assert await rows(user_db, 'SELECT user_id, rating FROM rated_vc_users') == [
            ('u1', 1510)
        ]

    async def test_a_finished_vc_is_left_as_it_is(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        await user_db.finish_rated_vc(vc_id)
        assert await user_db.record_rated_vc_results(vc_id, {'u1': 10}) == {}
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
        await user_db.cancel_duel(duelid, Duel.DECLINED)
        assert await open_duel(user_db, make_problem, 2, 1) != duelid

    async def test_a_rating_step_outside_a_transaction_is_refused(self, user_db):
        await user_db.register_duelist(1)
        with pytest.raises(RuntimeError, match='step of a transaction'):
            await user_db.update_duel_rating(1, 50)
        assert await user_db.get_duel_rating(1) == 1500

    async def test_a_rating_step_rolled_back_leaves_nothing(self, user_db):
        await user_db.register_duelist(1)
        with pytest.raises(ValueError, match='undo'):
            async with user_db.transaction():
                await user_db.update_duel_rating(1, 50)
                raise ValueError('undo')
        assert await user_db.get_duel_rating(1) == 1500


class TestRatedVcMembers:
    async def test_a_member_in_an_ongoing_one_is_named(self, user_db):
        await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1', 'u2'])
        with pytest.raises(RatedVcBusyError) as busy:
            await user_db.create_rated_vc(
                43, 1000.0, 2000.0, 'guild1', ['u3', 'u2', 'u1']
            )
        assert busy.value.user_ids == ['u2', 'u1']
        assert len(await user_db.get_ongoing_rated_vc_ids()) == 1

    async def test_a_member_whose_contest_finished_can_take_another(self, user_db):
        vc_id = await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', ['u1'])
        await user_db.finish_rated_vc(vc_id)
        assert await user_db.create_rated_vc(43, 1000.0, 2000.0, 'guild1', [1]) != vc_id
        assert await user_db.create_rated_vc(44, 0.0, 1.0, 'guild1', ['u1'])

    @pytest.mark.parametrize(
        'user_ids', [[], ['u1', 'u1'], [1, '1']], ids=['none', 'twice', 'as text']
    )
    async def test_a_list_without_each_member_once_is_refused(self, user_db, user_ids):
        with pytest.raises(ValueError):
            await user_db.create_rated_vc(42, 1000.0, 2000.0, 'guild1', user_ids)
        assert await rows(user_db, 'SELECT id FROM rated_vcs') == []

    async def test_results_rate_each_member_once(self, user_db):
        vc_id = await user_db.create_rated_vc(
            42, 1000.0, 2000.0, 'guild1', ['u1', 'u2', 'u3']
        )
        await user_db.update_vc_rating(vc_id, 'u3', 1700)  # by a finish tried before

        changes = await user_db.record_rated_vc_results(
            vc_id, {'u1': 40, 'u2': None, 'u3': 99}
        )

        assert changes == {'u1': (1500, 1540)}
        assert await rows(
            user_db, 'SELECT user_id, rating FROM rated_vc_users ORDER BY user_id'
        ) == [('u1', 1540), ('u3', 1700)]
        assert (await user_db.get_rated_vc(vc_id)).status == RatedVC.FINISHED

    async def test_leaving_removes_only_from_the_ongoing_one(self, user_db):
        old = await user_db.create_rated_vc(42, 0.0, 1.0, 'guild1', ['u1'])
        await user_db.record_rated_vc_results(old, {'u1': 10})
        assert await user_db.leave_ongoing_rated_vc('u1') == 0
        new = await user_db.create_rated_vc(43, 2.0, 3.0, 'guild1', ['u1'])
        assert await user_db.leave_ongoing_rated_vc('u1') == 1
        assert await user_db.get_rated_vc_user_ids(new) == []
        assert await user_db.get_vc_rating('u1') == 1510


class TestHandleRace:
    async def test_two_members_linking_one_handle_at_once(self, user_db):
        results = await asyncio.gather(
            user_db.set_handle(1, 10, 'tourist'),
            user_db.set_handle(2, 10, 'tourist'),
            return_exceptions=True,
        )
        assert results[0] == 1
        assert isinstance(results[1], UniqueConstraintFailed)
        assert results[1].handle == 'tourist'
        assert await user_db.get_user_id('tourist', 10) == 1

    async def test_switching_to_a_taken_handle_keeps_both_links(self, user_db):
        await user_db.set_handle(1, 10, 'tourist')
        await user_db.set_handle(2, 10, 'jiangly')
        with pytest.raises(UniqueConstraintFailed):
            await user_db.set_handle(2, 10, 'tourist')
        assert await user_db.get_handle(1, 10) == 'tourist'
        assert await user_db.get_handle(2, 10) == 'jiangly'

    async def test_a_member_may_link_their_own_handle_again(self, user_db):
        await user_db.set_handle(1, 10, 'tourist')
        await user_db.set_inactive([('10', '1')])
        assert await user_db.set_handle(1, 10, 'tourist') == 1
        assert await user_db.get_handles_for_guild(10) == [(1, 'tourist')]


class TestUpsertsKeepOneRow:
    @pytest.mark.parametrize(
        ('write', 'query', 'expected'),
        [
            (
                lambda db, n: db.set_reminder_settings(1, n, n + 1, f'[{n}]'),
                'SELECT * FROM reminder',
                ('1', '2', '3', '[2]'),
            ),
            (
                lambda db, n: db.set_rankup_channel(1, n),
                'SELECT * FROM rankup',
                ('1', '2'),
            ),
            (
                lambda db, n: db.set_rated_vc_channel(1, n),
                'SELECT * FROM rated_vc_settings',
                ('1', '2'),
            ),
            (
                lambda db, n: db.set_access_settings(1, f'{{"v": {n}}}'),
                'SELECT * FROM access_settings',
                ('1', '{"v": 2}'),
            ),
            (
                lambda db, n: db.add_starboard_emoji('1', 'star', n, n),
                'SELECT * FROM starboard_emoji_v1',
                ('1', 'star', 2, 2),
            ),
            (
                lambda db, n: db.set_starboard_channel('1', 'star', str(n)),
                'SELECT * FROM starboard_config_v1',
                ('1', 'star', '2'),
            ),
            (
                lambda db, n: db.update_vc_rating(1, 'u1', n),
                'SELECT * FROM rated_vc_users',
                (1, 'u1', 2),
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
        assert await user_db.enable_auto_role_update(1) == 1
        assert await user_db.enable_auto_role_update(1) == 1
        assert await rows(user_db, 'SELECT * FROM auto_role_update') == [('1',)]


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
