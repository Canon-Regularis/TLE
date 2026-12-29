"""Tests for the repositories of user.db (tle/util/db/user), which UserDbConn
holds: each on the one database it connected, their types where they always
were, and the flat methods that tle/access, tle/util/bot_roles and the KCPC
bridge call passed on to them.
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from discord.ext import commands

from tle.util import db
from tle.util.db import user_db_conn
from tle.util.db.user import duels, gitgud, handles, referrals
from tle.util.db.user._base import Repository
from tle.util.db.user.access_settings import AccessSettingsRepo
from tle.util.db.user.bot_roles import BotRoleRepo
from tle.util.db.user.duels import DuelRepo
from tle.util.db.user.gitgud import GitgudRepo
from tle.util.db.user.handles import HandleRepo
from tle.util.db.user.referrals import ReferralRepo
from tle.util.db.user.starboard import StarboardRepo
from tle.util.db.user_db_conn import (
    DatabaseDisabledError,
    DummyUserDbConn,
    UniqueConstraintFailed,
    UserDbConn,
)

REPOSITORIES = {
    'access_settings': AccessSettingsRepo,
    'bot_roles': BotRoleRepo,
    'duels': DuelRepo,
    'gitgud': GitgudRepo,
    'handles': HandleRepo,
    'referrals': ReferralRepo,
    'starboard': StarboardRepo,
}
# The tables whose SQL left UserDbConn for a repository.
MOVED_TABLES = (
    'starboard_',
    'bot_role',
    'access_settings',
    'cf_user_cache',
    'trust_referral',
    'challenge',
    'user_challenge',
    'duel',
    'duelist',
)
# Written by a repository alone; other features' queries still read it, until
# their own repositories take them.
WRITTEN_BY_A_REPOSITORY = ('user_handle',)
# The repositories' methods that UserDbConn passes on: for tle/access and
# tle/util/bot_roles, and the KCPC bridge, which don't depend on TLE's bot.
FLAT = {
    'get_bot_roles',
    'set_bot_role',
    'adopt_bot_role',
    'clear_bot_role',
    'get_all_access_settings',
    'set_access_settings',
    'get_handle',
    'get_user_id',
    'get_handles_for_guild',
}
FLAT_CALLERS = {
    'tle/access/cog.py',
    'tle/access/service.py',
    'tle/util/bot_roles.py',
    'tle/kcpc/bot/codeforces_links.py',
}
TLE = Path(user_db_conn.__file__).parents[2]  # tle/


def _moved_sql(source: str) -> list[str]:
    """The statements in ``source`` on a table that a repository took."""
    # With or without a schema: "main".user_handle.
    schema = r'(?:"?\w+"?\.)?"?'
    tables = '|'.join(MOVED_TABLES)
    statements = re.findall(
        rf'\b(?:FROM|INTO|UPDATE|TABLE|JOIN)\s+{schema}(?:{tables})\w*', source, re.I
    )
    written = '|'.join(WRITTEN_BY_A_REPOSITORY)
    # INSERT OR IGNORE INTO, UPDATE OR REPLACE and the like too.
    writes = re.findall(
        rf'\b(?:(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?'
        rf'|DELETE\s+FROM)\s+{schema}(?:{written})\b',
        source,
        re.I,
    )
    return statements + writes


def test_their_sql_is_in_the_repositories_alone() -> None:
    source = Path(user_db_conn.__file__).read_text(encoding='utf-8')
    assert _moved_sql(source) == []


@pytest.mark.parametrize(
    'statement',
    [
        'INSERT INTO user_handle VALUES (1)',
        'INSERT OR IGNORE INTO user_handle VALUES (1)',
        'REPLACE INTO user_handle VALUES (1)',
        'UPDATE user_handle SET active = 0',
        'UPDATE OR IGNORE user_handle SET active = 0',
        'DELETE FROM main.user_handle',
        'DELETE FROM "main"."user_handle"',
        'SELECT 1 FROM trust_referral',
        'SELECT 1 FROM main.cf_user_cache',
        'UPDATE user_challenge SET score = 0',
        'SELECT 1 FROM challenge WHERE id = 1',
        'UPDATE duelist SET rating = 1',
        'SELECT id FROM duel WHERE id = 1',
    ],
)
def test_sql_left_behind_would_be_found(statement: str) -> None:
    assert _moved_sql(f'_LEFT = {statement!r}') != []


@pytest.mark.parametrize(
    'statement',
    [
        'SELECT 1 FROM user_handle AS u',
        'SELECT 1 FROM other LEFT JOIN user_handle AS h',
    ],
)
def test_other_features_may_still_read_handles(statement: str) -> None:
    assert _moved_sql(f'_READ = {statement!r}') == []


def test_of_their_methods_userdbconn_has_the_flat_ones_alone() -> None:
    methods = {
        name
        for kind in REPOSITORIES.values()
        for name in vars(kind)
        if not name.startswith('__')
    }
    assert {name for name in vars(UserDbConn) if name in methods} == FLAT


def test_only_those_they_are_for_call_the_flat_methods() -> None:
    # Everyone else goes through the repositories, so a test that patches a
    # repository's method sees every call.
    repositories = ''.join(f'(?<!{name})' for name in REPOSITORIES)
    calls = re.compile(repositories + r'\.(?:' + '|'.join(sorted(FLAT)) + r')\(')
    callers = {
        path.relative_to(TLE.parent).as_posix()
        for path in TLE.rglob('*.py')
        if 'db' not in path.relative_to(TLE).parts[:2]
        and calls.search(path.read_text(encoding='utf-8'))
    }
    assert callers == FLAT_CALLERS


@pytest.mark.parametrize(
    ('name', 'home'),
    [
        ('UniqueConstraintFailed', handles),
        ('TooManyInactiveError', handles),
        ('StatusChange', handles),
        ('MASS_INACTIVE_MIN', handles),
        ('too_many_inactive', handles),
        ('Referral', referrals),
        ('ReferralClaim', referrals),
        ('REFERRAL_WINDOW', referrals),
        ('Gitgud', gitgud),
        ('ActiveChallenge', gitgud),
        ('Duel', duels),
        ('Winner', duels),
        ('DuelType', duels),
        ('DuelistBusyError', duels),
        ('DUEL_EXPIRY_TIME', duels),
    ],
)
def test_their_types_are_where_they_were(name: str, home: Any) -> None:
    # The cogs use them as db.X.
    assert getattr(db, name) is getattr(home, name)
    assert getattr(user_db_conn, name) is getattr(home, name)


async def test_their_errors_are_the_cogs_errors(user_db: UserDbConn) -> None:
    await user_db.handles.set_handle(1, 1, 'tourist')
    with pytest.raises(db.UniqueConstraintFailed) as raised:
        await user_db.handles.set_handle(2, 1, 'tourist')
    # Which the cogs' error handlers catch.
    assert isinstance(raised.value, db.UserDbError)
    assert isinstance(raised.value, commands.CommandError)


@pytest.mark.parametrize(('name', 'kind'), REPOSITORIES.items())
async def test_each_is_on_the_database_connected(
    user_db: UserDbConn, name: str, kind: type[Repository]
) -> None:
    repository = getattr(user_db, name)
    assert type(repository) is kind
    assert repository.database is user_db.database
    # One object for the connection's life, so that a test can patch it.
    assert getattr(user_db, name) is repository


async def _emoji_rows(user_db: UserDbConn) -> list[tuple[Any, ...]]:
    rows = await user_db.database.fetchall('SELECT * FROM starboard_emoji_v1')
    return [tuple(row) for row in rows]


async def test_a_change_through_one_is_seen_through_the_database(
    user_db: UserDbConn,
) -> None:
    await user_db.starboard.add_starboard_emoji(1, 'star', 3, 0)
    assert await _emoji_rows(user_db) == [(1, 'star', 3, 0)]


async def test_their_transactions_join_the_callers(user_db: UserDbConn) -> None:
    await user_db.starboard.add_starboard_emoji(1, 'star', 3, 0)

    async def delete_then_fail() -> None:
        async with user_db.transaction():
            assert await user_db.starboard.delete_starboard_emoji(1, 'star')
            raise RuntimeError('the caller fails')

    # A transaction of its own would wait for the caller's lock for ever.
    with pytest.raises(RuntimeError, match='the caller fails'):
        await asyncio.wait_for(delete_then_fail(), timeout=5)
    # Undone with the caller's block.
    assert await _emoji_rows(user_db) == [(1, 'star', 3, 0)]


async def test_their_transactions_are_one_change(
    user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await user_db.starboard.add_starboard_emoji(1, 'star', 3, 0)
    await user_db.starboard.set_starboard_channel(1, 'star', 9)
    database = user_db.database
    execute = database.execute

    async def fail_on_the_config(sql: str, *args: Any, **kwargs: Any) -> Any:
        if 'starboard_config_v1' in sql:
            raise RuntimeError('the second statement fails')
        return await execute(sql, *args, **kwargs)

    monkeypatch.setattr(database, 'execute', fail_on_the_config)
    with pytest.raises(RuntimeError, match='the second statement fails'):
        await user_db.starboard.delete_starboard_emoji(1, 'star')
    monkeypatch.undo()
    # The emoji's row, deleted first, came back with the failure.
    assert await _emoji_rows(user_db) == [(1, 'star', 3, 0)]


async def test_a_starboard_entry_is_read_at_one_moment(
    user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await user_db.starboard.add_starboard_emoji(1, 'star', 3, 0)
    await user_db.starboard.set_starboard_channel(1, 'star', 9)
    database = user_db.database
    fetchone = database.fetchone
    deletes: list[asyncio.Task[bool]] = []

    async def delete_after_the_first_read(sql: str, *args: Any) -> Any:
        row = await fetchone(sql, *args)
        if not deletes:
            # Another task deletes the emoji between the entry's two reads.
            deletes.append(
                asyncio.create_task(user_db.starboard.delete_starboard_emoji(1, 'star'))
            )
            await asyncio.wait(deletes, timeout=0.5)
        return row

    monkeypatch.setattr(database, 'fetchone', delete_after_the_first_read)
    # The delete waits for the entry's transaction, so both reads see the emoji.
    assert await user_db.starboard.get_starboard_entry(1, 'star') == (9, 3, 0)
    assert await deletes[0]
    assert await user_db.starboard.get_starboard_entry(1, 'star') is None


async def test_a_rename_is_checked_and_made_at_one_moment(
    user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    await user_db.handles.set_handle(1, 1, 'tourist')
    database = user_db.database
    fetchone = database.fetchone
    links: list[asyncio.Task[int]] = []

    async def link_after_the_check(sql: str, *args: Any) -> Any:
        row = await fetchone(sql, *args)
        if not links:
            # Another member links the new handle between the check and the
            # rename.
            links.append(
                asyncio.create_task(user_db.handles.set_handle(2, 1, 'Tourist2'))
            )
            await asyncio.wait(links, timeout=0.5)
        return row

    monkeypatch.setattr(database, 'fetchone', link_after_the_check)
    # The link waits for the rename's transaction, so the rename is made...
    assert await user_db.handles.rename_handle(1, 1, 'tourist', 'Tourist2')
    # ...and the link finds the handle taken.
    with pytest.raises(UniqueConstraintFailed):
        await links[0]
    assert await user_db.handles.get_handles_for_guild(1) == [(1, 'Tourist2')]


async def test_they_use_a_database_set_after_they_were_made(
    user_db: UserDbConn,
) -> None:
    # As extra/benchmark_db.py does: it opens the file itself.
    other = UserDbConn(':memory:')
    for read in (
        other.starboard.get_starboard_emojis(1),
        other.bot_roles.get_bot_roles(1),
        other.access_settings.get_all_access_settings(),
        other.handles.get_handle(1, 1),
        other.referrals.referrals_by(1, 1),
        other.gitgud.check_challenge(1),
        other.duels.is_duelist(1),
    ):
        with pytest.raises(AssertionError, match='not connected'):
            await read
    other._db = user_db._db
    await other.starboard.set_starboard_channel(1, 'star', 9)
    await other.bot_roles.set_bot_role(1, 'duel', 5)
    await other.access_settings.set_access_settings(1, '{}')
    await other.handles.set_handle(1, 1, 'tourist')
    await other.referrals.claim_referral(1, 2, 3, now=10.0, cap=None)
    problem = SimpleNamespace(name='A', contestId=1, index='A')
    await other.gitgud.new_challenge(1, 5.0, problem, 10, guild_id=1, handle='tourist')
    await other.duels.register_duelist(1)
    assert await user_db.starboard.get_starboard_emojis(1) == ['star']
    assert await user_db.get_bot_roles(1) == {'duel': 5}
    assert await user_db.get_all_access_settings() == [(1, '{}')]
    assert await user_db.handles.get_handle(1, 1) == 'tourist'
    assert [r.target_id for r in await user_db.referrals.referrals_by(1, 2)] == [3]
    assert (await user_db.gitgud.check_challenge(1)).problem_name == 'A'
    assert await user_db.duels.is_duelist(1)


@pytest.mark.parametrize('name', REPOSITORIES)
def test_none_is_reached_under_nodb(name: str) -> None:
    with pytest.raises(DatabaseDisabledError):
        getattr(DummyUserDbConn(), name)


@pytest.mark.parametrize(
    ('method', 'repository', 'args', 'result'),
    [
        ('get_bot_roles', 'bot_roles', (1,), {'duel': 5}),
        ('set_bot_role', 'bot_roles', (1, 'duel', 5), None),
        ('adopt_bot_role', 'bot_roles', (1, 'duel', 5), 7),
        ('clear_bot_role', 'bot_roles', (1, 'duel'), 1),
        ('get_all_access_settings', 'access_settings', (), [(1, '{}')]),
        ('set_access_settings', 'access_settings', (1, '{}'), None),
        ('get_handle', 'handles', (1, 2), 'tourist'),
        ('get_user_id', 'handles', ('tourist', 2), 1),
        ('get_handles_for_guild', 'handles', (2,), [(1, 'tourist')]),
    ],
)
async def test_the_flat_methods_pass_each_call_on(
    user_db: UserDbConn,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    repository: str,
    args: tuple[Any, ...],
    result: Any,
) -> None:
    # tle/access, tle/util/bot_roles and the KCPC bridge call these, without
    # TLE's bot.
    passed = AsyncMock(return_value=result)
    monkeypatch.setattr(getattr(user_db, repository), method, passed)
    assert await getattr(user_db, method)(*args) == result
    passed.assert_awaited_once_with(*args)
