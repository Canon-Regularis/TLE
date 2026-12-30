"""Daily copies of the databases, and their restore.

TLE starts ``Backups`` for user.db, and for kcpc.db when KCPC runs. Each
database is copied with SQLite's backup call, which reads the committed data
while the bot runs, into ``backups/`` next to it. The copy is checked, then
renamed to ``<file name>.<UTC time>.bak``, so a copy that has that name is
whole and sound. The newest ``KEEP`` copies of each database are kept, and the
last copy of each of the ``KEEP`` latest days.

A database is copied when its newest copy is about a day old, so the time of
day of the first copy, when the bot first starts, stays. Its age is read from
the copies' names, so nothing is stored, and a restart changes nothing.

A failed or late copy logs one warning, which reaches the log channel, until a
copy succeeds again. Late means its newest copy is over ``LATE_AFTER`` old: a
second job watches for that, reading file names alone, so it still warns if a
copy hangs.

``restore`` puts a copy back, with the bot stopped (see ``tle.restore``).
"""

import asyncio
import logging
import os
import re
import shutil
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from tle.kcpc.core.clock import UTC, Clock
from tle.kcpc.core.db import (
    SIDE_FILES,
    Database,
    keep_private,
    leave_wal,
    make_private,
)
from tle.kcpc.core.errors import BackupError, describe_error
from tle.kcpc.core.migrations import schema_version
from tle.kcpc.core.schedule import Every
from tle.kcpc.core.scheduler import JobStatus, ScheduledJob, Scheduler
from tle.kcpc.core.timeutil import describe_duration

logger = logging.getLogger(__name__)

# The copies of each database that are kept: the newest KEEP, and the last
# copy of each of the KEEP latest days that have one, so that copies made on
# demand never push a week of daily copies out.
KEEP = 7
# The folder, next to each database, that holds its copies.
FOLDER = 'backups'
# A database is copied when its newest copy is this old. Under a day, so that
# the hourly check copies it at the same hour each day, not an hour later.
DUE_AFTER = timedelta(hours=23, minutes=30)
# A newest copy older than this is late: a day's copy is missing.
LATE_AFTER = timedelta(hours=26)

COPY_JOB = 'backups.copy'
WATCH_JOB = 'backups.watch'
_CHECK_INTERVAL = timedelta(hours=1)
# The watch job runs half way between two copy checks.
_WATCH_ANCHOR = datetime(2026, 1, 1, 0, 30, tzinfo=UTC)

_STAMP_FORMAT = '%Y%m%dT%H%M%SZ'
_STAMP = r'\d{8}T\d{6}Z'


@dataclass(frozen=True)
class Copy:
    """One checked copy of a database."""

    name: str  # the database's file name, e.g. 'user.db'
    path: Path
    taken_at: datetime
    size: int  # in bytes


@dataclass(frozen=True)
class CopyResult:
    """What became of copying one database: the copy, or why there is none."""

    name: str
    copy: Copy | None
    error: str | None


@dataclass(frozen=True)
class BackupStatus:
    """One database's newest copy, for ``/kcpc status``."""

    name: str
    last_copy: datetime | None
    late: bool
    error: str | None = None  # why its copies can't be listed


@dataclass(frozen=True)
class Restored:
    """What ``restore`` did."""

    database: Path
    copy: Path
    version: int  # the restored database's schema version
    # Where the database it replaced, and its -wal, -shm and -journal files,
    # were kept.
    kept: tuple[Path, ...]


@dataclass
class _Target:
    """A database to copy, and how its copies have gone since the bot started."""

    db: Database
    name: str
    folder: Path
    failures: int = 0  # failed copies in a row
    warned: bool = False  # a warning was logged since the last good copy


class Backups:
    """Copies ``databases`` every day, and on demand; skips in-memory ones.

    It runs its jobs on a scheduler of its own: KCPC's runs only when KCPC
    does. With ``ready``, they wait for ``ready()`` first, as KCPC's do.
    """

    def __init__(
        self,
        databases: Sequence[Database],
        clock: Clock,
        *,
        ready: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._targets = [
            _Target(db, Path(db.path).name, Path(db.path).parent / FOLDER)
            for db in databases
            if not db.is_memory
        ]
        self._clock = clock
        # One copy at a time, scheduled or asked for.
        self._lock = asyncio.Lock()
        self._started_at: datetime | None = None
        self._scheduler = Scheduler(None, clock, ready=ready)
        self._scheduler.add(
            ScheduledJob(
                COPY_JOB,
                Every(_CHECK_INTERVAL),
                self._copy_due,
                persistent=False,
                run_on_start=True,
            )
        )
        self._scheduler.add(
            ScheduledJob(
                WATCH_JOB,
                Every(_CHECK_INTERVAL, anchor=_WATCH_ANCHOR),
                self._watch,
                persistent=False,
            )
        )

    def start(self) -> None:
        """Start the jobs: the first copy comes as soon as they are ready."""
        if self._started_at is None:
            self._started_at = self._clock.now()
        self._scheduler.start()

    async def stop(self) -> None:
        """Stop the jobs, after any copy in progress. Idempotent.

        A copy is never cancelled half way: its SQLite connection would be
        closed while aiosqlite's thread still uses it.
        """
        async with self._lock:
            await self._scheduler.stop()

    async def back_up_now(self) -> list[CopyResult]:
        """Copy every database now, and say how each went."""
        async with self._lock:
            return [await self._back_up(target) for target in self._targets]

    def jobs(self) -> list[JobStatus]:
        """The status of the backups' own jobs (copy and watch), for
        ``;meta tasks``.
        """
        return self._scheduler.status()

    def status(self) -> list[BackupStatus]:
        """Each database's newest copy, and whether it is late."""
        now = self._clock.now()
        statuses = []
        for target in self._targets:
            try:
                newest = _newest(target)
            except BackupError as exc:
                statuses.append(BackupStatus(target.name, None, False, str(exc)))
                continue
            statuses.append(
                BackupStatus(
                    name=target.name,
                    last_copy=None if newest is None else newest.taken_at,
                    late=self._late_since(newest, now) is not None,
                )
            )
        return statuses

    async def _copy_due(self, slot: datetime) -> None:
        """The copy job: copy each database whose newest copy is old enough."""
        async with self._lock:
            now = self._clock.now()
            for target in self._targets:
                try:
                    newest = _newest(target)
                except BackupError:
                    newest = None  # the copy fails too, and says why
                if newest is None or now - newest.taken_at >= DUE_AFTER:
                    await self._back_up(target)

    async def _watch(self, slot: datetime) -> None:
        """The watch job: warn once about each database whose copy is late.

        It never waits for the lock, so a copy that hangs can't hold it up.
        """
        now = self._clock.now()
        for target in self._targets:
            if target.warned:
                continue
            try:
                newest = _newest(target)
            except BackupError:
                continue  # the copy job warns of it
            since = self._late_since(newest, now)
            if since is None:
                continue
            target.warned = True
            age = describe_duration(now - since)
            if newest is None:
                logger.warning(
                    'There is no copy of %s yet, %s after the bot started: '
                    'copying it may be stuck',
                    target.name,
                    age,
                )
            else:
                logger.warning(
                    'The newest copy of %s is %s old, though one is made every '
                    'day: copying it may be stuck',
                    target.name,
                    age,
                )

    def _late_since(self, newest: Copy | None, now: datetime) -> datetime | None:
        """If a copy is late, the time it is late from; else None.

        That is the newest copy's time, or the start if there is no copy.
        """
        since = self._started_at if newest is None else newest.taken_at
        if since is None or now - since <= LATE_AFTER:
            return None
        return since

    async def _back_up(self, target: _Target) -> CopyResult:
        """Copy one database, logging how it went. Call under the lock."""
        try:
            copy = await self._copy(target)
        except Exception as error:
            self._log_failure(target, error)
            return CopyResult(target.name, None, describe_error(error))
        if target.failures:
            logger.info(
                'Backed up %s again, after %d failed attempts',
                target.name,
                target.failures,
            )
        elif target.warned:
            logger.info('Backed up %s, whose copy was late', target.name)
        target.failures = 0
        target.warned = False
        logger.info(
            'Backed up %s to %s (%s)',
            target.name,
            copy.path,
            describe_size(copy.size),
        )
        return CopyResult(target.name, copy, None)

    async def _copy(self, target: _Target) -> Copy:
        taken_at = self._clock.now().replace(microsecond=0)
        stamp = taken_at.strftime(_STAMP_FORMAT)
        partial = target.folder / f'{target.name}.{stamp}.partial'
        final = target.folder / f'{target.name}.{stamp}.bak'
        await asyncio.to_thread(_prepare, target)
        try:
            version = await schema_version(target.db)
            await target.db.backup_to(partial)
            await asyncio.to_thread(check_copy, partial, expected_version=version)
            os.replace(partial, final)
        except BaseException:
            _remove_with_side_files(partial)
            raise
        await asyncio.to_thread(_prune, target)
        return Copy(target.name, final, taken_at, final.stat().st_size)

    def _log_failure(self, target: _Target, error: Exception) -> None:
        target.failures += 1
        if target.warned:
            logger.info(
                'Could not back up %s again (%d failures in a row): %s',
                target.name,
                target.failures,
                describe_error(error),
            )
            return
        target.warned = True
        try:
            newest = _newest(target)
        except BackupError:
            age = "its copies can't be listed"
        else:
            age = (
                'it has no copy yet'
                if newest is None
                else 'its newest copy is '
                f'{describe_duration(self._clock.now() - newest.taken_at)} old'
            )
        logger.warning(
            'Could not back up %s: %s. The bot tries again every hour; %s',
            target.name,
            describe_error(error),
            age,
            exc_info=error,
        )


def copies(folder: Path, name: str) -> list[Copy]:
    """The copies of the database called ``name`` in ``folder``, newest first.

    Raises ``BackupError`` if the folder exists but can't be listed.
    """
    pattern = re.compile(rf'{re.escape(name)}\.({_STAMP})\.bak')
    found = []
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise BackupError(f"Can't list {folder}: {exc}") from exc
    for path in entries:
        match = pattern.fullmatch(path.name)
        if match is None:
            continue
        taken_at = datetime.strptime(match[1], _STAMP_FORMAT).replace(tzinfo=UTC)
        try:
            size = path.stat().st_size
        except FileNotFoundError:  # deleted meanwhile
            continue
        except OSError as exc:
            raise BackupError(f"Can't read {path}: {exc}") from exc
        found.append(Copy(name, path, taken_at, size))
    found.sort(key=lambda copy: copy.taken_at, reverse=True)
    return found


def check_copy(path: Path, *, expected_version: int | None = None) -> int:
    """Check that ``path`` holds a whole, sound database; return its schema version.

    Raises ``BackupError`` if it can't be read, fails SQLite's integrity check,
    has no tables, or has another version than ``expected_version``.
    """
    # Read-only, and immutable: only the file itself is read, never a -wal
    # beside it, and nothing is written.
    uri = f'{path.resolve().as_uri()}?mode=ro&immutable=1'
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            problems = [row[0] for row in conn.execute('PRAGMA integrity_check')]
            tables = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            ).fetchone()[0]
            version = 0
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'schema_version'"
            ).fetchone():
                version = conn.execute(
                    'SELECT COALESCE(MAX(version), 0) FROM schema_version'
                ).fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise BackupError(f'{path.name} is not a readable database: {exc}') from exc
    if problems != ['ok']:
        raise BackupError(
            f'{path.name} fails its integrity check: {"; ".join(problems[:3])}'
        )
    if not tables:
        raise BackupError(f'{path.name} has no tables')
    if expected_version is not None and version != expected_version:
        raise BackupError(
            f'{path.name} has schema version {version}, not {expected_version}'
        )
    return int(version)


def database_for(copy: Path) -> Path:
    """The database that ``copy`` is a copy of, from its name and folder.

    A daily copy ``<dir>/backups/<name>.<time>.bak`` and a copy made before an
    upgrade, ``<dir>/<name>.v<N>.bak``, are both of ``<dir>/<name>``.
    """
    daily = re.fullmatch(rf'(.+)\.{_STAMP}\.bak', copy.name)
    if daily is not None and copy.parent.name == FOLDER:
        return copy.parent.parent / daily[1]
    before_upgrade = re.fullmatch(r'(.+)\.v\d+\.bak', copy.name)
    if before_upgrade is not None:
        return copy.parent / before_upgrade[1]
    raise BackupError(
        f'{copy.name} is not named as a copy of a database: expected '
        f'{FOLDER}/<name>.<time>.bak or <name>.v<N>.bak'
    )


def restore(copy: Path, database: Path, *, now: datetime) -> Restored:
    """Put ``copy`` in place of ``database``. Run it with the bot stopped.

    The copy is checked, then copied beside the database and checked again.
    The database it replaces, if any, is kept beside it as
    ``<name>.replaced-<time>``. Its -wal, -shm and -journal files, if any, go
    beside that, even without the database: SQLite would apply them to the
    restored file. The new
    file then takes the database's place in one step, so the database is never
    missing, which would make the bot start an empty one.

    Raises ``BackupError`` if a check fails, and ``OSError`` if a file can't be
    written; the database is then as it was.
    """
    version = check_copy(copy)
    restoring = database.with_name(f'{database.name}.restoring')
    try:
        make_private(restoring)
        shutil.copyfile(copy, restoring)
        # A copy made before copies were one file, before an upgrade say, is
        # marked as WAL.
        leave_wal(restoring)
        check_copy(restoring, expected_version=version)
    except BaseException:
        _remove_with_side_files(restoring)
        raise
    stamp = now.astimezone(UTC).strftime(_STAMP_FORMAT)
    replaced = database.with_name(f'{database.name}.replaced-{stamp}')
    kept: list[Path] = []
    if database.exists():
        make_private(replaced)
        shutil.copyfile(database, replaced)
        kept.append(replaced)
    # Even with the database gone, deleted by hand say: a -wal left from a
    # crash would be applied to the restored file.
    for suffix in SIDE_FILES:
        side = database.with_name(database.name + suffix)
        if side.exists():
            moved = replaced.with_name(replaced.name + suffix)
            os.replace(side, moved)
            kept.append(moved)
            # The move keeps its mode, which may be from before files were
            # made private. Only a warning if it can't change, as when another
            # account owns the file: the restore is under way.
            keep_private(moved)
    os.replace(restoring, database)
    return Restored(database=database, copy=copy, version=version, kept=tuple(kept))


def describe_size(size: int) -> str:
    """A file size for people, e.g. ``'512 B'``, ``'48.2 kB'`` or ``'1.3 MB'``."""
    if size < 1000:
        return f'{size} B'
    value = float(size)
    for unit in ('kB', 'MB', 'GB'):
        value /= 1000
        if value < 1000 or unit == 'GB':
            break
    return f'{value:.1f} {unit}'


def _newest(target: _Target) -> Copy | None:
    found = copies(target.folder, target.name)
    return found[0] if found else None


def _prepare(target: _Target) -> None:
    """Make the database's backup folder private, and its copies, and remove
    what a copy that never finished left there.
    """
    target.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkdir's mode is reduced by the umask, and an older folder keeps its own.
    os.chmod(target.folder, 0o700)
    partial = re.compile(
        rf'{re.escape(target.name)}\.{_STAMP}\.partial(-journal|-wal|-shm)?'
    )
    for path in target.folder.iterdir():
        if partial.fullmatch(path.name):
            path.unlink(missing_ok=True)
    # Copies made before copies were private, before an upgrade too.
    before_upgrade = re.compile(rf'{re.escape(target.name)}\.v\d+\.bak')
    for path in target.folder.parent.iterdir():
        if before_upgrade.fullmatch(path.name):
            os.chmod(path, 0o600)
    for copy in copies(target.folder, target.name):
        os.chmod(copy.path, 0o600)


def _prune(target: _Target) -> None:
    """Delete the copies that ``KEEP`` doesn't keep; a failure is only a warning."""
    try:
        found = copies(target.folder, target.name)
    except BackupError as exc:
        logger.warning('Could not delete the old copies of %s: %s', target.name, exc)
        return
    last_of_day: dict[date, Copy] = {}
    for copy in found:  # newest first
        last_of_day.setdefault(copy.taken_at.date(), copy)
    kept = {copy.path for copy in found[:KEEP]}
    kept |= {copy.path for copy in list(last_of_day.values())[:KEEP]}
    for old in found:
        if old.path in kept:
            continue
        try:
            old.path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning('Could not delete the old copy %s: %s', old.path, exc)


def _remove_with_side_files(path: Path) -> None:
    for suffix in ('', *SIDE_FILES):
        try:
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        except OSError:
            logger.warning('Could not remove %s%s', path, suffix, exc_info=True)
