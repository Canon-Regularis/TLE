"""How SQLite reads the lookups of user.db, cache.db and kcpc.db: each finds
its rows by an index, without reading a whole table that grows.

A step that starts with SCAN reads a whole table, or a whole index; only the
steps a case allows may. The plans are SQLite's own, without statistics, as
in a file the bot made.
"""

import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import pytest

from tests.queryplans import plans_of
from tle.kcpc.core.migrations import open_database
from tle.kcpc.features.contests.results_repo import ResultRepo
from tle.util.db.cache_db_conn import CacheDbConn
from tle.util.db.user_db_conn import UserDbConn

Call = Callable[[Any], Awaitable[object]]
# A member's duels are found by either of the indexes by member.
DUEL_INDEX = r'ix_duel_challeng(er|ee)_status'


def check(steps: list[str], index: str, allowed: str | None = None) -> None:
    """No step reads a whole table but those ``allowed``, and ``index`` serves
    one of them; both are regexes.
    """
    scans = [
        step
        for step in steps
        if step.startswith('SCAN') and not (allowed and re.search(allowed, step))
    ]
    assert scans == [], steps
    assert any(re.search(index, step) for step in steps), steps


USER_LOOKUPS: list[tuple[str, Call, str, str | None]] = [
    (
        'fetch_cf_user',
        lambda db: db.handles.fetch_cf_user('Tourist'),
        'ix_cf_user_cache_upper_handle',
        None,
    ),
    (
        'get_user_id',
        lambda db: db.handles.get_user_id('Tourist', 1),
        'ix_user_handle_guild_upper_handle',
        None,
    ),
    (
        # Each member's account, whatever its case.
        'get_cf_users_for_guild',
        lambda db: db.handles.get_cf_users_for_guild(1),
        'ix_cf_user_cache_upper_handle',
        None,
    ),
    (
        'mark_active_members',
        lambda db: db.handles.mark_active_members(1, [1]),
        # Either index by server serves.
        r'ix_user_handle_guild_(upper_)?handle',
        None,
    ),
    (
        'rank_update_claims',
        lambda db: db.rank_updates.rank_update_claims(1950),
        'sqlite_autoindex_rank_update_1',
        None,
    ),
    (
        'rename_handle',
        lambda db: db.handles.rename_handle(1, 1, 'Tourist', 'tourist'),
        'ix_user_handle_guild_upper_handle',
        None,
    ),
    (
        'remove_handle',
        lambda db: db.handles.remove_handle('Tourist', 1),
        'ix_user_handle_guild_upper_handle',
        None,
    ),
    (
        'check_duel_challenge',
        lambda db: db.duels.check_duel_challenge(1),
        DUEL_INDEX,
        None,
    ),
    (
        'check_duel_accept',
        lambda db: db.duels.check_duel_accept(1),
        DUEL_INDEX,
        None,
    ),
    (
        'check_duel_decline',
        lambda db: db.duels.check_duel_decline(1),
        DUEL_INDEX,
        None,
    ),
    (
        'check_duel_withdraw',
        lambda db: db.duels.check_duel_withdraw(1),
        DUEL_INDEX,
        None,
    ),
    (
        'check_duel_draw',
        lambda db: db.duels.check_duel_draw(1),
        DUEL_INDEX,
        None,
    ),
    (
        'check_duel_complete',
        lambda db: db.duels.check_duel_complete(1),
        DUEL_INDEX,
        None,
    ),
    ('get_duels', lambda db: db.duels.get_duels(1), DUEL_INDEX, None),
    (
        'last_unaccepted_challenge',
        lambda db: db.duels.last_unaccepted_challenge(1, 2),
        DUEL_INDEX,
        None,
    ),
    (
        'get_duel_wins',
        lambda db: db.duels.get_duel_wins(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_duel_problem_names',
        lambda db: db.duels.get_duel_problem_names(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_pair_duels',
        lambda db: db.duels.get_pair_duels(1, 2),
        DUEL_INDEX,
        None,
    ),
    (
        'get_num_duel_completed',
        lambda db: db.duels.get_num_duel_completed(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_num_duel_draws',
        lambda db: db.duels.get_num_duel_draws(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_num_duel_losses',
        lambda db: db.duels.get_num_duel_losses(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_num_duel_declined',
        lambda db: db.duels.get_num_duel_declined(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_num_duel_rdeclined',
        lambda db: db.duels.get_num_duel_rdeclined(1),
        DUEL_INDEX,
        None,
    ),
    (
        'get_ranked_duelists',
        lambda db: db.duels.get_ranked_duelists(1),
        DUEL_INDEX,
        # The duelists, one row a member, best rated first.
        r'^SCAN d\b',
    ),
    ('howgud', lambda db: db.gitgud.howgud(1), 'ix_challenge_user_id_issue_time', None),
    (
        'get_noguds',
        lambda db: db.gitgud.get_noguds(1),
        'ix_challenge_user_id_issue_time',
        None,
    ),
    ('gitlog', lambda db: db.gitgud.gitlog(1), 'ix_challenge_user_id_issue_time', None),
    (
        'get_starboard_original',
        lambda db: db.starboard.get_starboard_original(1),
        'ix_starboard_message_v1_starboard_msg_id',
        None,
    ),
    (
        'remove_starboard_message by repost',
        lambda db: db.starboard.remove_starboard_message(starboard_msg_id=1),
        'ix_starboard_message_v1_starboard_msg_id',
        None,
    ),
    (
        'get_pending_duels',
        lambda db: db.duels.get_pending_duels(),
        'ix_duel_pending_expires_at',
        # Every pending duel: the whole of that small index, never the table.
        r'USING COVERING INDEX ix_duel_pending_expires_at',
    ),
    ('offer_draw', lambda db: db.duels.offer_draw(1, 2), 'INTEGER PRIMARY KEY', None),
    (
        'get_handles_anywhere',
        lambda db: db.handles.get_handles_anywhere(1),
        'sqlite_autoindex_user_handle_1',
        None,
    ),
    (
        'get_ongoing_rated_vc_ids',
        lambda db: db.rated_vcs.get_ongoing_rated_vc_ids(),
        'ix_rated_vcs_status',
        None,
    ),
    (
        'get_vc_rating',
        lambda db: db.rated_vcs.get_vc_rating(1),
        'ix_rated_vc_users_user_id_vc_id',
        None,
    ),
    (
        'get_vc_rating_history',
        lambda db: db.rated_vcs.get_vc_rating_history(1),
        'ix_rated_vc_users_user_id_vc_id',
        None,
    ),
    (
        'leave_ongoing_rated_vc',
        lambda db: db.rated_vcs.leave_ongoing_rated_vc(1, 1),
        'ix_rated_vc_users_user_id_vc_id',
        None,
    ),
    (
        'get_bot_roles',
        lambda db: db.get_bot_roles(1),
        'sqlite_autoindex_bot_role_1',
        None,
    ),
    (
        'get_unposted_rated_vc_ids',
        lambda db: db.rated_vcs.get_unposted_rated_vc_ids(),
        'ix_rated_vcs_results_unposted',
        None,
    ),
    (
        'get_rated_vc_results',
        lambda db: db.rated_vcs.get_rated_vc_results(1),
        'sqlite_autoindex_rated_vc_users_1',
        None,
    ),
    (
        'get_ongoing_rated_vc_of',
        lambda db: db.rated_vcs.get_ongoing_rated_vc_of(1),
        'ix_rated_vc_users_user_id_vc_id',
        None,
    ),
    (
        'leave_rated_vc',
        lambda db: db.rated_vcs.leave_rated_vc(1, 1, now=0.0),
        'sqlite_autoindex_rated_vc_users_1',
        None,
    ),
    (
        'get_rated_vc_members',
        lambda db: db.rated_vcs.get_rated_vc_members(1),
        'sqlite_autoindex_rated_vc_users_1',
        None,
    ),
    (
        'get_vc_ratings_for_guild',
        lambda db: db.rated_vcs.get_vc_ratings_for_guild(1),
        'ix_rated_vc_users_user_id_vc_id',
        None,
    ),
    (
        'claim_referral',
        lambda db: db.referrals.claim_referral(1, 2, 3, now=0.0, cap=3),
        'ix_trust_referral_referrer',
        # The at most ``cap`` rows the index found.
        r'^SCAN \(subquery|^SCAN \w+$',
    ),
    (
        'referrals_by',
        lambda db: db.referrals.referrals_by(1, 2),
        'ix_trust_referral_referrer',
        None,
    ),
    (
        'referrals_of',
        lambda db: db.referrals.referrals_of(1, 2),
        'ix_trust_referral_target',
        None,
    ),
]


@pytest.mark.parametrize(
    ('call', 'index', 'allowed'),
    [case[1:] for case in USER_LOOKUPS],
    ids=[case[0] for case in USER_LOOKUPS],
)
async def test_a_user_db_lookup_uses_an_index(
    user_db: UserDbConn, call: Call, index: str, allowed: str | None
) -> None:
    check(await plans_of(user_db.database, lambda: call(user_db)), index, allowed)


async def test_gitlog_reads_a_members_challenges_in_order(user_db: UserDbConn) -> None:
    steps = await plans_of(user_db.database, lambda: user_db.gitgud.gitlog(1))
    assert not any('TEMP B-TREE' in step for step in steps), steps


async def test_finishing_a_rated_vc_reads_each_members_rating_by_an_index(
    user_db: UserDbConn,
) -> None:
    vc_id = await user_db.rated_vcs.create_rated_vc(1, 0.0, 1.0, 7, [1, 2])
    steps = await plans_of(
        user_db.database,
        lambda: user_db.rated_vcs.record_rated_vc_results(vc_id, {1: 5, 2: None}),
    )
    check(steps, 'ix_rated_vc_users_user_id_vc_id')


@pytest.mark.parametrize(
    'trigger_query',
    [
        # The duel triggers' check.
        """
        SELECT 1 FROM duel
        WHERE status IN (0, 4) AND (
            challenger IN (?, ?) OR challengee IN (?, ?)
        )
        """,
        # The rated vc triggers' check.
        """
        SELECT 1 FROM rated_vc_users AS u JOIN rated_vcs AS v ON v.id = u.vc_id
        WHERE u.user_id = ? AND u.vc_id != ? AND v.status = 0
        """,
    ],
    ids=['duel', 'rated vc'],
)
async def test_the_triggers_check_by_an_index(
    user_db: UserDbConn, trigger_query: str
) -> None:
    params = (1, 2, 1, 2) if 'duel' in trigger_query else (1, 1)
    rows = await user_db.database.fetchall(
        f'EXPLAIN QUERY PLAN {trigger_query}', params
    )
    steps = [row[3] for row in rows]
    assert [step for step in steps if step.startswith('SCAN')] == [], steps


CACHE_LOOKUPS: list[tuple[str, Call, str, str | None]] = [
    (
        'get_rating_changes_for_handle',
        lambda db: db.get_rating_changes_for_handle('tourist'),
        'ix_rating_change_handle_time_rating',
        None,
    ),
    (
        'get_latest_rating_by_handle',
        lambda db: db.get_latest_rating_by_handle(),
        'ix_rating_change_handle_time_rating',
        # Every handle's latest rating: the whole index, but not the table.
        r'USING COVERING INDEX ix_rating_change_handle_time_rating',
    ),
    (
        'get_rating_changes_for_contest',
        lambda db: db.get_rating_changes_for_contest(1),
        'sqlite_autoindex_rating_change_1',
        None,
    ),
    (
        'has_rating_changes_saved',
        lambda db: db.has_rating_changes_saved(1),
        'sqlite_autoindex_rating_change_1',
        None,
    ),
    (
        'contests_with_rating_changes',
        lambda db: db.contests_with_rating_changes([1, 2, 3]),
        'sqlite_autoindex_rating_change_1',
        # The ids asked about.
        r'^SCAN (ids|\d+ CONSTANT ROWS)',
    ),
    (
        'replace_rating_changes',
        lambda db: db.replace_rating_changes([1], []),
        'sqlite_autoindex_rating_change_1',
        None,
    ),
    (
        'fetch_problemset',
        lambda db: db.fetch_problemset(1),
        'sqlite_autoindex_problem2_1',
        None,
    ),
    (
        'fetch_problemsets',
        lambda db: db.fetch_problemsets([1, 2, 3]),
        'sqlite_autoindex_problem2_1',
        None,
    ),
    (
        'fetch_problem_counts',
        lambda db: db.fetch_problem_counts(),
        'sqlite_autoindex_problem2_1',
        # Every contest's count: the whole index, but not the table.
        r'USING COVERING INDEX sqlite_autoindex_problem2_1',
    ),
]


@pytest.mark.parametrize(
    ('call', 'index', 'allowed'),
    [case[1:] for case in CACHE_LOOKUPS],
    ids=[case[0] for case in CACHE_LOOKUPS],
)
async def test_a_cache_db_lookup_uses_an_index(
    cache_db: CacheDbConn, call: Call, index: str, allowed: str | None
) -> None:
    check(await plans_of(cache_db.database, lambda: call(cache_db)), index, allowed)


async def test_the_claimants_of_a_handle_are_found_by_an_index() -> None:
    db = await open_database(':memory:')
    try:
        repo = ResultRepo(db)
        steps = await plans_of(
            db,
            lambda: repo.claimants(
                'atcoder', 'alice', 3, now=datetime(2026, 1, 1, tzinfo=timezone.utc)
            ),
        )
    finally:
        await db.close()
    check(steps, 'ix_contest_result_entry_handle')
