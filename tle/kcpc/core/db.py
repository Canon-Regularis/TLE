"""A database: one shared aiosqlite connection with serialized access.

KCPC's database uses it, and so do TLE's user and cache databases, each with
options of its own (see ``Database.open``).

Every statement goes through one ``asyncio.Lock``. A transaction belongs to the
task that opened it, compared by task identity rather than a ContextVar, so a
child task never piggy-backs on its parent's transaction: it waits for the lock
like any other task. Inside the owning task, nested ``transaction()`` blocks join
the outer one. Writes made outside a transaction get one of their own; reads
made outside one see only committed data.

Commits and rollbacks are shielded from cancellation, and the lock is not handed
to another task until they have finished, so a cancelled task cannot leave the
connection mid-transaction for the next one.
"""

import asyncio
import functools
import logging
import os
import sqlite3
import stat
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

Row = aiosqlite.Row
# Makes a row of a cursor's result, as sqlite3's ``Connection.row_factory``.
RowFactory = Callable[[sqlite3.Cursor, tuple[Any, ...]], Any]

MEMORY_PATH = ':memory:'
KCPC_NAME = 'KCPC database'
SYNCHRONOUS_MODES = frozenset({'OFF', 'NORMAL', 'FULL', 'EXTRA'})


@dataclass(frozen=True)
class ExecResult:
    """What a write statement did.

    ``lastrowid`` is only meaningful after an INSERT that added a row: for any
    other statement SQLite reports the connection's most recent insert.
    """

    rowcount: int
    lastrowid: int | None


class Database:
    """A serialized async SQLite connection. Create one with ``Database.open``."""

    def __init__(
        self, conn: aiosqlite.Connection, path: str, name: str = KCPC_NAME
    ) -> None:
        self._conn = conn
        self._path = path
        self._name = name  # in log lines
        self._lock = asyncio.Lock()
        self._owner: asyncio.Task[Any] | None = None
        # The latest commit or rollback. It can outlive its task if that task is
        # cancelled while waiting for it, so the next lock holder waits for it.
        self._finishing: asyncio.Future[None] | None = None
        self._closed = False

    @classmethod
    async def open(
        cls,
        path: str | Path,
        *,
        name: str = KCPC_NAME,
        synchronous: str = 'FULL',
        foreign_keys: bool = True,
        row_factory: RowFactory | None = aiosqlite.Row,
    ) -> 'Database':
        """Connect to ``path`` and configure the connection.

        The defaults are KCPC's. ``name`` names the database in log lines;
        ``synchronous`` is SQLite's setting of that name; rows are made by
        ``row_factory``, or are tuples if it is None.

        This does not run migrations; see ``migrations.open_database``.
        """
        if synchronous not in SYNCHRONOUS_MODES:
            raise ValueError(f'Unknown synchronous mode {synchronous!r}')
        location = str(path)
        is_memory = location == MEMORY_PATH
        if not is_memory:
            Path(location).parent.mkdir(parents=True, exist_ok=True)
            # Before SQLite creates it, which would use the umask; SQLite gives
            # the -journal, -wal and -shm files it makes later the same mode.
            keep_private(Path(location), create=True)
            for suffix in SIDE_FILES:
                side = Path(location + suffix)
                if side.exists():
                    keep_private(side)
        # isolation_level=None: autocommit, so sqlite3 never opens a transaction
        # implicitly. Transactions are begun explicitly by transaction().
        conn = await aiosqlite.connect(location, isolation_level=None)
        try:
            # aiosqlite types it as a class; sqlite3 takes any callable.
            conn.row_factory = row_factory  # type: ignore[assignment]  # sqlite3 takes any callable
            await _configure(
                conn,
                name=name,
                is_memory=is_memory,
                synchronous=synchronous,
                foreign_keys=foreign_keys,
            )
        except BaseException:
            await conn.close()
            raise
        return cls(conn, location, name)

    @property
    def path(self) -> str:
        return self._path

    @property
    def is_memory(self) -> bool:
        return self._path == MEMORY_PATH

    @property
    def closed(self) -> bool:
        """Whether ``close`` has run: every use since raises
        ``sqlite3.ProgrammingError``.
        """
        return self._closed

    async def close(self) -> None:
        """Wait for work in progress, then close the connection. Idempotent."""
        self._refuse_inside_own_transaction('close the database')
        async with self._lock:
            if self._closed:
                return
            await self._wait_for_finishing()
            self._closed = True
            await self._conn.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator['Database']:
        """Run the block in one transaction: commit on success, roll back on error.

        Inside the owning task a nested ``transaction()`` joins the outer one, and
        the outermost block alone commits or rolls back: an error that a nested
        block raises but the outer block handles does not undo the nested writes.

        Any other task, including one started inside the block, waits for the
        lock. So never await such a task from inside a transaction, and keep
        network calls (HTTP, Discord) out of it: every other task waits
        meanwhile. Never publish a post inside one either: its claim must be
        committed before it is sent, so the ledger refuses (see
        ``Publisher.publish``).
        """
        if self.in_transaction():
            yield self
            return
        async with self._exclusive():
            self._owner = asyncio.current_task()
            try:
                await self._run('BEGIN IMMEDIATE')
                yield self
            except BaseException:
                await self._finish(self._rollback())
                raise
            else:
                await self._finish(self._commit())
            finally:
                self._owner = None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> ExecResult:
        """Run one statement, in a transaction of its own unless inside one."""
        async with self.transaction():
            return await self._run(sql, params)

    async def executemany(self, sql: str, seq: Iterable[Sequence[Any]]) -> int:
        """Run ``sql`` once per parameter set, atomically; return the total rowcount."""
        # Materialize here: aiosqlite would otherwise iterate ``seq`` on its
        # worker thread.
        param_sets = list(seq)
        async with self.transaction():
            async with self._conn.executemany(sql, param_sets) as cursor:
                return cursor.rowcount

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Row | None:
        async with self._reading():
            async with self._conn.execute(sql, params) as cursor:
                return await cursor.fetchone()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Row]:
        async with self._reading():
            return list(await self._conn.execute_fetchall(sql, params))

    async def fetchval(self, sql: str, params: Sequence[Any] = ()) -> Any:
        """The first column of the first row, or None if there are no rows."""
        row = await self.fetchone(sql, params)
        return None if row is None else row[0]

    async def backup_to(self, dest: str | Path) -> None:
        """Copy the committed database to ``dest``, replacing what is there.

        The copy is one file, without WAL, and only the bot's user may read it.
        """
        self._refuse_inside_own_transaction('back up the database')
        make_private(Path(dest))
        # aiosqlite runs the backup on its worker thread, so the target must be a
        # plain sqlite3 connection that may be used from any thread.
        target = sqlite3.connect(str(dest), check_same_thread=False)
        try:
            async with self._exclusive():
                await self._conn.backup(target)
        finally:
            target.close()
        # The backup copies the source's header, WAL mark included, so the copy
        # would make -wal and -shm files beside it whenever it is opened.
        await asyncio.to_thread(leave_wal, Path(dest))

    def in_transaction(self) -> bool:
        """Whether the calling task is inside one of its ``transaction()`` blocks.

        A task started inside the block is not: it waits for the lock instead.
        """
        return self._owner is not None and self._owner is asyncio.current_task()

    def _refuse_inside_own_transaction(self, action: str) -> None:
        # Waiting for the lock would deadlock: this task already holds it.
        if self.in_transaction():
            raise RuntimeError(f'Cannot {action} inside one of its transactions')

    @asynccontextmanager
    async def _reading(self) -> AsyncIterator[None]:
        """Read access: direct for the owner, else the lock without a transaction."""
        if self.in_transaction():
            yield
        else:
            async with self._exclusive():
                yield

    @asynccontextmanager
    async def _exclusive(self) -> AsyncIterator[None]:
        """Hold the lock, with the connection open and outside any transaction."""
        async with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError('Cannot operate on a closed database.')
            await self._wait_for_finishing()
            await self._discard_stale_transaction()
            yield

    async def _wait_for_finishing(self) -> None:
        # A commit or rollback abandoned by a cancelled task may still be queued
        # on aiosqlite's worker thread. Until it has run, the connection is still
        # in the previous owner's transaction.
        if self._finishing is not None and not self._finishing.done():
            await asyncio.wait({self._finishing})

    async def _discard_stale_transaction(self) -> None:
        # Owners always finish their transactions, so this only happens if a
        # rollback failed or SQL such as BEGIN was run outside transaction().
        if self._conn.in_transaction:
            logger.warning('Rolling back a %s transaction left open', self._name)
            await self._finish(self._rollback())

    async def _run(self, sql: str, params: Sequence[Any] = ()) -> ExecResult:
        async with self._conn.execute(sql, params) as cursor:
            return ExecResult(rowcount=cursor.rowcount, lastrowid=cursor.lastrowid)

    async def _finish(self, operation: Coroutine[Any, Any, None]) -> None:
        """Run a commit or rollback to completion, even if the caller is cancelled.

        The operation runs as a task of its own under ``asyncio.shield``. If the
        caller is cancelled while waiting for it, the operation carries on and
        the next lock holder waits for it (see ``_exclusive``).
        """
        task = asyncio.ensure_future(operation)
        self._finishing = task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                task.add_done_callback(
                    functools.partial(_log_abandoned_failure, self._name)
                )
            raise

    async def _commit(self) -> None:
        try:
            await self._conn.commit()
        except BaseException:
            # A failed COMMIT (e.g. a deferred foreign key violation) leaves the
            # transaction open.
            await self._rollback()
            raise

    async def _rollback(self) -> None:
        """Roll back, logging rather than raising any failure.

        Rollbacks run while another error is already on its way to the caller,
        and that error is the one worth reporting.
        """
        try:
            await self._conn.rollback()
        except Exception:
            logger.exception('Rolling back a %s transaction failed', self._name)


# What SQLite adds to a database's name for the files beside it.
SIDE_FILES = ('-journal', '-wal', '-shm')


def make_private(path: Path | str) -> None:
    """Make ``path`` a file that only its owner may read or write.

    A new file is created that way; an existing one keeps its content. SQLite
    gives a database's -journal, -wal and -shm files the database's mode.
    """
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    # O_CREAT's mode applies only to a new file. On Windows this sets nothing
    # but the read-only flag, which it leaves off.
    os.chmod(path, 0o600)


def keep_private(path: Path, *, create: bool = False) -> None:
    """Make ``path`` a file only its owner may use, or warn.

    An existing file keeps its owner's read and write bits and loses the rest,
    so one its owner made read-only stays so. With ``create``, a missing file
    is made 0600 by ``make_private``; otherwise the file must exist. If the
    mode can't be changed, because the file belongs to another account say,
    this warns and carries on: a bot that ran before keeps running.
    """
    try:
        try:
            current = os.stat(path).st_mode
        except FileNotFoundError:
            if not create:
                raise
            make_private(path)
        else:
            # Not make_private: its open for writing fails on a read-only file
            # before the chmod, which the owner may still make.
            os.chmod(path, stat.S_IMODE(current) & 0o600)
    except OSError as exc:
        try:
            mode = f'{os.stat(path).st_mode & 0o777:04o}'
        except OSError:
            mode = 'unknown'
        logger.warning(
            'Could not make %s private, so other accounts on this machine may '
            'be able to read it (its mode is %s): %s. Give it to the account '
            'the bot runs as.',
            path,
            mode,
            exc,
        )


def leave_wal(path: Path) -> None:
    """Take the database at ``path`` out of WAL mode, so that it is one file."""
    conn = sqlite3.connect(path)
    try:
        # Opening it saw the WAL mark; this checkpoints, removes the -wal and
        # -shm files, and marks it as using a rollback journal.
        conn.execute('PRAGMA journal_mode = DELETE')
    finally:
        conn.close()


async def _configure(
    conn: aiosqlite.Connection,
    *,
    name: str,
    is_memory: bool,
    synchronous: str,
    foreign_keys: bool,
) -> None:
    """Set the connection's pragmas, outside any transaction."""
    # First, so that switching to WAL waits for other connections, not fails.
    await _pragma(conn, 'busy_timeout = 5000')
    if not is_memory:
        mode = await _pragma(conn, 'journal_mode = WAL')
        if str(mode).lower() != 'wal':
            logger.warning('Could not enable WAL for the %s (mode %s)', name, mode)
    # KCPC's is FULL, not NORMAL: in WAL mode NORMAL syncs the log only at
    # checkpoints, so a commit can be undone by a power loss or an OS crash. A
    # delivery's claim must be on disk before its post is sent, or an unclean
    # reboot could post it again. FULL costs one sync of the log per commit.
    await _pragma(conn, f'synchronous = {synchronous}')
    await _pragma(conn, f'foreign_keys = {"ON" if foreign_keys else "OFF"}')


async def _pragma(conn: aiosqlite.Connection, pragma: str) -> Any:
    """Run ``PRAGMA <pragma>`` and return its first value, if it has one."""
    async with conn.execute(f'PRAGMA {pragma}') as cursor:
        row = await cursor.fetchone()
    return None if row is None else row[0]


def _log_abandoned_failure(name: str, task: asyncio.Future[None]) -> None:
    """Report a commit that failed after the task waiting for it was cancelled."""
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error(
            'A %s commit failed after its task was cancelled', name, exc_info=error
        )
