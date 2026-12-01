"""Tests for tests/dbfaults.py: it must catch a change that isn't atomic."""

import asyncio
from collections.abc import AsyncIterator

import pytest

from tests.dbfaults import (
    InjectedFault,
    assert_no_open_transaction,
    fails_cleanly_at_every_statement,
    pause_at,
    snapshot,
)
from tle.kcpc.core.db import Database


@pytest.fixture
async def database() -> AsyncIterator[Database]:
    db = await Database.open(':memory:', row_factory=None)
    await db.execute('CREATE TABLE item (name TEXT PRIMARY KEY)')
    await db.execute("INSERT INTO item (name) VALUES ('old')")
    yield db
    await db.close()


async def test_an_atomic_change_passes_and_its_statements_are_counted(
    database: Database,
) -> None:
    async def change() -> None:
        async with database.transaction():
            await database.fetchval('SELECT COUNT(*) FROM item')
            await database.execute("INSERT INTO item (name) VALUES ('a')")
            await database.execute("INSERT INTO item (name) VALUES ('b')")

    assert await fails_cleanly_at_every_statement(database, change) == 3
    assert await database.fetchall('SELECT name FROM item ORDER BY name') == [
        ('a',),
        ('b',),
        ('old',),
    ]


async def test_a_change_of_two_transactions_is_caught(database: Database) -> None:
    async def change() -> None:
        await database.execute("INSERT INTO item (name) VALUES ('a')")
        await database.execute("INSERT INTO item (name) VALUES ('b')")

    with pytest.raises(AssertionError, match='statement 2 failed and left a trace'):
        await fails_cleanly_at_every_statement(database, change)


async def test_a_change_of_the_schema_is_caught(database: Database) -> None:
    async def change() -> None:
        await database.execute('CREATE TABLE other (id INTEGER)')
        await database.execute('CREATE TABLE more (id INTEGER)')

    with pytest.raises(AssertionError, match='left a trace'):
        await fails_cleanly_at_every_statement(database, change)


async def test_a_change_that_handles_the_failure_must_still_leave_nothing(
    database: Database,
) -> None:
    async def change() -> None:
        try:
            await database.execute("INSERT INTO item (name) VALUES ('a')")
            await database.execute("INSERT INTO item (name) VALUES ('b')")
        except InjectedFault:
            pass

    with pytest.raises(AssertionError, match='left a trace'):
        await fails_cleanly_at_every_statement(database, change)


async def test_an_error_made_of_the_failure_counts_as_the_failure(
    database: Database,
) -> None:
    async def change() -> None:
        try:
            async with database.transaction():
                await database.execute("INSERT INTO item (name) VALUES ('a')")
        except InjectedFault as fault:
            raise ValueError('refused') from fault

    assert await fails_cleanly_at_every_statement(database, change) == 1


async def test_an_error_of_the_change_itself_is_raised(database: Database) -> None:
    async def change() -> None:
        raise ValueError('a bug')

    with pytest.raises(ValueError, match='a bug'):
        await fails_cleanly_at_every_statement(database, change)


async def test_a_transaction_left_open_is_caught(database: Database) -> None:
    await database.fetchall('BEGIN')  # SQL that bypasses transaction()
    with pytest.raises(AssertionError):
        assert_no_open_transaction(database)
    await database.fetchval('SELECT 1')  # the database rolls it back first
    assert_no_open_transaction(database)


async def test_a_paused_change_holds_others_until_released(
    database: Database,
) -> None:
    async def change() -> None:
        async with database.transaction():
            await database.execute("INSERT INTO item (name) VALUES ('a')")
            await database.execute("INSERT INTO item (name) VALUES ('b')")

    async with pause_at(database, "VALUES ('b')", after=True) as pause:
        task = asyncio.create_task(change())
        await pause.reached.wait()
        reader = asyncio.create_task(database.fetchval('SELECT COUNT(*) FROM item'))
        await asyncio.sleep(0.02)
        assert database._lock.locked()  # the change holds the lock
        assert not reader.done()
        pause.release.set()
        await task
        assert await reader == 3


async def test_a_paused_statement_can_be_made_to_fail(database: Database) -> None:
    async def change() -> None:
        async with database.transaction():
            await database.execute("INSERT INTO item (name) VALUES ('a')")
            await database.execute("INSERT INTO item (name) VALUES ('b')")

    async with pause_at(database, "VALUES ('b')") as pause:
        task = asyncio.create_task(change())
        await pause.reached.wait()
        pause.error = InjectedFault('failed while held')
        pause.release.set()
        with pytest.raises(InjectedFault):
            await task
    assert await database.fetchall('SELECT name FROM item') == [('old',)]


async def test_a_snapshot_shows_rows_and_schema(database: Database) -> None:
    shown = await snapshot(database)
    assert shown['item'] == ["('old',)"]
    assert any('CREATE TABLE item' in line for line in shown[''])
