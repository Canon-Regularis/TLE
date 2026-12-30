"""Tests for the repositories of user.db (tle/util/db/user), which UserDbConn
holds: each on the one database it connected, their types where they always
were, the flat methods that tle/access, tle/util/bot_roles and the KCPC
bridge call passed on to them, and no SQL left in UserDbConn itself.
"""

import ast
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
from tle.util.db.user import (
    duels,
    gitgud,
    handles,
    rated_vcs,
    referrals,
    reminders,
)
from tle.util.db.user._base import Repository
from tle.util.db.user.access_settings import AccessSettingsRepo
from tle.util.db.user.bot_roles import BotRoleRepo
from tle.util.db.user.duels import DuelRepo
from tle.util.db.user.gitgud import GitgudRepo
from tle.util.db.user.handles import HandleRepo
from tle.util.db.user.rank_updates import RankUpdateRepo
from tle.util.db.user.rated_vcs import RatedVcRepo
from tle.util.db.user.referrals import ReferralRepo
from tle.util.db.user.reminders import ReminderRepo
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
    'rank_updates': RankUpdateRepo,
    'rated_vcs': RatedVcRepo,
    'referrals': ReferralRepo,
    'reminders': ReminderRepo,
    'starboard': StarboardRepo,
}
# The repositories' methods that UserDbConn passes on: for tle/access and
# tle/util/bot_roles, and the KCPC bridge, which don't depend on TLE's bot.
FLAT = {
    'get_bot_roles',
    'set_bot_role',
    'adopt_bot_role',
    'clear_bot_role',
    'get_all_access_settings',
    'set_access_settings',
    'get_rated_vc_channel',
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


# A statement of SQL, as this code base writes it: in capitals.
_SQL = re.compile(
    r'\bSELECT\b.*\bFROM\b'
    r'|\b(?:INSERT|REPLACE)\b.*\bINTO\b'
    r'|\bUPDATE\s+\S+\s+SET\b'
    r'|\bDELETE\s+FROM\b'
    r'|\b(?:CREATE|ALTER|DROP)\s+(?:TABLE|INDEX|TRIGGER|VIEW)\b'
    r'|\bWITH\b.*\bAS\s*\(',
    re.S,
)


def _sql_in(source: str) -> list[str]:
    """The strings in ``source`` that hold SQL, docstrings aside."""
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):  # an f-string, read whole
            texts.append(
                ''.join(
                    part.value if isinstance(part, ast.Constant) else '{}'
                    for part in node.values
                )
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                texts.append(node.value)
    return [text for text in texts if _SQL.search(text)]


def test_userdbconn_holds_no_sql_of_its_own() -> None:
    source = Path(user_db_conn.__file__).read_text(encoding='utf-8')
    assert _sql_in(source) == []


@pytest.mark.parametrize(
    'source',
    [
        "_LEFT = 'SELECT 1 FROM duel'",
        "_LEFT = 'INSERT OR IGNORE INTO reminder VALUES (1)'",
        "_LEFT = 'REPLACE INTO rankup VALUES (1)'",
        "_LEFT = 'UPDATE rated_vc_users SET rating = 1'",
        "_LEFT = 'DELETE FROM main.rated_vcs'",
        "_LEFT = 'CREATE TABLE t (x)'",
        "_LEFT = 'WITH x AS (SELECT 1) SELECT 2'",
        '_LEFT = """\n    SELECT id\n    FROM duel\n"""',
        "def f(x):\n    return f'SELECT {x} FROM duel'",
        "def f():\n    'A docstring.'\n    return 'DELETE FROM duel'",
    ],
)
def test_sql_left_behind_would_be_found(source: str) -> None:
    assert _sql_in(source) != []


@pytest.mark.parametrize(
    'source',
    [
        '"""The module, which reads SELECT 1 FROM duel."""',
        "class C:\n    'Its docstring: DELETE FROM duel.'",
        'def f():\n    """UPDATE duelist SET rating, said its docstring."""',
        "_MESSAGE = 'Database not connected. Call connect() first.'",
        "_MESSAGE = 'Select a channel from the list, then update the settings.'",
    ],
)
def test_words_that_are_not_sql_are_not_found(source: str) -> None:
    assert _sql_in(source) == []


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
        ('MemberAccount', handles),
        ('Referral', referrals),
        ('ReferralClaim', referrals),
        ('REFERRAL_WINDOW', referrals),
        ('Gitgud', gitgud),
        ('ActiveChallenge', gitgud),
        ('Gudgitter', gitgud),
        ('GitlogEntry', gitgud),
        ('Duel', duels),
        ('Winner', duels),
        ('DuelType', duels),
        ('DuelistBusyError', duels),
        ('DUEL_EXPIRY_TIME', duels),
        ('PendingChallenge', duels),
        ('ChallengeReceived', duels),
        ('ChallengeSent', duels),
        ('DrawableDuel', duels),
        ('OngoingDuel', duels),
        ('PendingExpiry', duels),
        ('DuelWin', duels),
        ('FinishedDuel', duels),
        ('RecentDuel', duels),
        ('OngoingDuelLine', duels),
        ('Duelist', duels),
        ('OfficialDuelResult', duels),
        ('DEFAULT_VC_RATING', rated_vcs),
        ('RatedVC', rated_vcs),
        ('RatedVcLeave', rated_vcs),
        ('ResultsPost', rated_vcs),
        ('RatedVcBusyError', rated_vcs),
        ('RatedVcRow', rated_vcs),
        ('RatedVcMember', rated_vcs),
        ('RatedVcResult', rated_vcs),
        ('VcRatingPoint', rated_vcs),
        ('ReminderSettings', reminders),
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


async def test_a_leave_is_checked_and_made_at_one_moment(
    user_db: UserDbConn, monkeypatch: pytest.MonkeyPatch
) -> None:
    vc_id = await user_db.rated_vcs.create_rated_vc(1, 0.0, 100.0, 1, [1, 2])
    database = user_db.database
    fetchone = database.fetchone
    second: list[asyncio.Task[db.RatedVcLeave]] = []

    async def leave_again_after_the_check(sql: str, *args: Any) -> Any:
        row = await fetchone(sql, *args)
        if not second:
            # The member leaves again between the first leave's check and its
            # change.
            second.append(
                asyncio.create_task(user_db.rated_vcs.leave_rated_vc(vc_id, 1, now=6.0))
            )
            await asyncio.wait(second, timeout=0.5)
        return row

    monkeypatch.setattr(database, 'fetchone', leave_again_after_the_check)
    # The second leave waits for the first's transaction, so the first takes
    # the member out...
    left = await user_db.rated_vcs.leave_rated_vc(vc_id, 1, now=5.0)
    assert left is db.RatedVcLeave.FREE
    # ...and the second finds them gone.
    assert await second[0] is db.RatedVcLeave.NOT_IN
    assert await user_db.rated_vcs.get_rated_vc_user_ids(vc_id) == [2]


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
        other.reminders.get_reminder_settings(1),
        other.rank_updates.get_rankup_channel(1),
        other.rated_vcs.get_rated_vc_channel(1),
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
    await other.reminders.set_reminder_settings(1, 2, 3, '[10]')
    await other.rank_updates.set_rankup_channel(1, 4)
    await other.rated_vcs.set_rated_vc_channel(1, 6)
    assert await user_db.starboard.get_starboard_emojis(1) == ['star']
    assert await user_db.get_bot_roles(1) == {'duel': 5}
    assert await user_db.get_all_access_settings() == [(1, '{}')]
    assert await user_db.handles.get_handle(1, 1) == 'tourist'
    assert [r.target_id for r in await user_db.referrals.referrals_by(1, 2)] == [3]
    assert (await user_db.gitgud.check_challenge(1)).problem_name == 'A'
    assert await user_db.duels.is_duelist(1)
    assert (await user_db.reminders.get_reminder_settings(1)).channel_id == 2
    assert await user_db.rank_updates.get_rankup_channel(1) == 4
    assert await user_db.rated_vcs.get_rated_vc_channel(1) == 6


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
        ('get_rated_vc_channel', 'rated_vcs', (1,), 6),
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
