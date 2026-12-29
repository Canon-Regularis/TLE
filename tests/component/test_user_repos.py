"""Tests for the repositories of user.db (tle/util/db/user), which UserDbConn
holds: each on the one database it connected, and the flat methods that
tle/access and tle/util/bot_roles call passed on to them.
"""

import asyncio
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tle.util.db import user_db_conn
from tle.util.db.user._base import Repository
from tle.util.db.user.access_settings import AccessSettingsRepo
from tle.util.db.user.bot_roles import BotRoleRepo
from tle.util.db.user.starboard import StarboardRepo
from tle.util.db.user_db_conn import (
    DatabaseDisabledError,
    DummyUserDbConn,
    UserDbConn,
)

REPOSITORIES = {
    'access_settings': AccessSettingsRepo,
    'bot_roles': BotRoleRepo,
    'starboard': StarboardRepo,
}
# The tables whose SQL left UserDbConn for a repository.
MOVED_TABLES = ('starboard_', 'bot_role', 'access_settings')


def test_their_sql_is_in_the_repositories_alone() -> None:
    source = Path(user_db_conn.__file__).read_text(encoding='utf-8')
    tables = '|'.join(MOVED_TABLES)
    statements = re.findall(
        rf'\b(?:FROM|INTO|UPDATE|TABLE|JOIN)\s+"?(?:{tables})\w*', source, re.I
    )
    assert statements == []
    assert [name for name in vars(UserDbConn) if 'starboard' in name] == []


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


async def test_they_use_a_database_set_after_they_were_made(
    user_db: UserDbConn,
) -> None:
    # As extra/benchmark_db.py does: it opens the file itself.
    other = UserDbConn(':memory:')
    for read in (
        other.starboard.get_starboard_emojis(1),
        other.bot_roles.get_bot_roles(1),
        other.access_settings.get_all_access_settings(),
    ):
        with pytest.raises(AssertionError, match='not connected'):
            await read
    other._db = user_db._db
    await other.starboard.set_starboard_channel(1, 'star', 9)
    await other.bot_roles.set_bot_role(1, 'duel', 5)
    await other.access_settings.set_access_settings(1, '{}')
    assert await user_db.starboard.get_starboard_emojis(1) == ['star']
    assert await user_db.get_bot_roles(1) == {'duel': 5}
    assert await user_db.get_all_access_settings() == [(1, '{}')]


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
    # tle/access and tle/util/bot_roles call these, without TLE's bot.
    passed = AsyncMock(return_value=result)
    monkeypatch.setattr(getattr(user_db, repository), method, passed)
    assert await getattr(user_db, method)(*args) == result
    passed.assert_awaited_once_with(*args)
