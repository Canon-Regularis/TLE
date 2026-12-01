"""Make a database's statements fail, or wait, to test that its changes are
atomic.

Each statement that a ``tle.kcpc.core.db.Database`` runs through ``execute``,
``executemany``, ``fetchone`` or ``fetchall`` counts (``fetchval`` goes
through ``fetchone``). BEGIN, COMMIT and ROLLBACK don't: ``transaction()``
runs them directly.

- ``fails_cleanly_at_every_statement`` makes a change fail at its first
  statement, then its second, and so on, and checks each time that it left
  nothing behind.
- ``pause_at`` holds a change at a statement, so that another can run then.
"""

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from tle.kcpc.core.db import Database

_COUNTED = ('execute', 'executemany', 'fetchone', 'fetchall')


class InjectedFault(sqlite3.OperationalError):
    """The failure a test made a statement raise."""


@dataclass
class Pause:
    """Where a change waits: ``reached`` is set when it gets to the statement,
    and it goes on once ``release`` is set; or, if ``error`` is set by then,
    the statement raises it.
    """

    pattern: str
    after: bool
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    error: BaseException | None = None
    used: bool = False


class _Statements:
    """Counts the statements of one database, failing or pausing at some."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.count = 0
        self.fail_at: int | None = None
        self.failed = False
        self.pauses: list[Pause] = []

    def install(self) -> None:
        for name in _COUNTED:
            setattr(self.database, name, self._wrap(name, getattr(Database, name)))

    def uninstall(self) -> None:
        for name in _COUNTED:
            self.database.__dict__.pop(name, None)

    def _wrap(
        self, name: str, method: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def counted(sql: str, *args: Any) -> Any:
            self.count += 1
            if self.count == self.fail_at:
                self.failed = True
                raise InjectedFault(f'statement {self.count} failed: {_one_line(sql)}')
            pause = self._pause_for(sql)
            if pause is not None and not pause.after:
                await _wait(pause)
            result = await method(self.database, sql, *args)
            if pause is not None and pause.after:
                await _wait(pause)
            return result

        counted.__name__ = name
        return counted

    def _pause_for(self, sql: str) -> Pause | None:
        for pause in self.pauses:
            if not pause.used and pause.pattern in _one_line(sql):
                pause.used = True
                return pause
        return None


async def _wait(pause: Pause) -> None:
    pause.reached.set()
    await pause.release.wait()
    if pause.error is not None:
        raise pause.error


def _one_line(sql: str) -> str:
    return re.sub(r'\s+', ' ', sql).strip()


@asynccontextmanager
async def pause_at(
    database: Database, pattern: str, *, after: bool = False
) -> AsyncIterator[Pause]:
    """Hold the first statement whose SQL, on one line, contains ``pattern``:
    before it runs, or with ``after``, once it has run.

    A change held inside a transaction holds the database's lock, so others
    wait for it.
    """
    statements = _Statements(database)
    pause = Pause(_one_line(pattern), after)
    statements.pauses.append(pause)
    statements.install()
    try:
        yield pause
    finally:
        pause.release.set()
        statements.uninstall()


async def snapshot(database: Database) -> dict[str, list[str]]:
    """The schema and every row of every table, in an order of their own."""
    schema = await database.fetchall(
        'SELECT type, name, tbl_name, sql FROM sqlite_master'
    )
    tables = [row[1] for row in schema if row[0] == 'table']
    shown = {'': sorted(repr(tuple(row)) for row in schema)}
    for table in tables:
        rows = await database.fetchall(f'SELECT * FROM "{table}"')
        shown[table] = sorted(repr(tuple(row)) for row in rows)
    return shown


def assert_no_open_transaction(database: Database) -> None:
    """Neither the database nor its connection is in a transaction, and its
    lock is free.
    """
    # The connection and the lock are private: they are what a change could
    # leave behind, and nothing public shows them.
    assert not database.in_transaction()
    assert not database._conn.in_transaction
    assert not database._lock.locked()


async def fails_cleanly_at_every_statement(
    database: Database, change: Callable[[], Awaitable[object]]
) -> int:
    """Make ``change`` fail at each of its statements in turn, and check that
    each failure leaves the database as it was, with no transaction open.

    A change may handle the failure itself, or raise another error for it; it
    must still leave nothing behind. Returns how many statements the change
    runs when nothing fails, once it has run in full.
    """
    statements = _Statements(database)
    statements.install()
    try:
        fail_at = 1
        while True:
            before = await _unfaulted(statements, snapshot(database))
            statements.count = 0
            statements.failed = False
            statements.fail_at = fail_at
            try:
                await change()
            except Exception:
                # The fault, or what the change made of it.
                if not statements.failed:
                    raise
            statements.fail_at = None
            if not statements.failed:
                return statements.count
            assert_no_open_transaction(database)
            after = await _unfaulted(statements, snapshot(database))
            assert after == before, f'statement {fail_at} failed and left a trace'
            fail_at += 1
    finally:
        statements.uninstall()


async def _unfaulted(statements: _Statements, read: Awaitable[Any]) -> Any:
    """``read``, without failing or counting its statements."""
    statements.fail_at = None
    count = statements.count
    try:
        return await read
    finally:
        statements.count = count
