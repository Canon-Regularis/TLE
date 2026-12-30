"""Tests for tle.kcpc.core.backups: the daily copies of the databases."""

import asyncio
import logging
import os
import sqlite3
import stat
from collections.abc import AsyncIterator, Callable
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from tests.kcpc.conftest import CLOCK_START
from tle.kcpc.core import backups as backups_module
from tle.kcpc.core.backups import KEEP, BackupStatus, Backups, check_copy
from tle.kcpc.core.clock import FakeClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.errors import BackupError
from tle.kcpc.core.migrations import ALL_MIGRATIONS, open_database

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
LATEST = len(ALL_MIGRATIONS)
FIRST = '20261001T120000Z'  # CLOCK_START
NO_SPACE = OSError(28, 'No space left on device')


@pytest.fixture
async def kcpc_db(tmp_path: Path) -> Database:
    db = await open_database(tmp_path / 'kcpc.db')
    await db.execute("INSERT INTO job_state (job, updated_at) VALUES ('probe', 0)")
    return db  # opened_databases closes it


@pytest.fixture
async def user_db(tmp_path: Path) -> Database:
    # A second database, in the same folder, named as TLE's.
    return await open_database(tmp_path / 'user.db')


@pytest.fixture
async def backups(
    kcpc_db: Database, user_db: Database, clock: FakeClock
) -> AsyncIterator[Backups]:
    service = Backups([kcpc_db, user_db], clock)
    yield service
    await service.stop()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return tmp_path / 'backups'


@pytest.fixture
def warnings(caplog: pytest.LogCaptureFixture) -> Callable[[], list[str]]:
    """Every record at WARNING or above, from any logger, so far."""
    caplog.set_level(logging.INFO)
    return lambda: [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
    ]


async def eventually(condition: Callable[[], bool], what: str) -> None:
    """Wait (up to 5 s of real time) until ``condition()`` holds."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f'Timed out waiting until {what}')


async def start(backups: Backups, clock: FakeClock, *, sleepers: int = 2) -> None:
    """Start the jobs, and wait until the first copies are done."""
    backups.start()
    await eventually(
        lambda: clock.pending_sleepers == sleepers, 'the jobs wait for their slots'
    )


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def no_space(dest: Path) -> None:
    """A ``backup_to`` that fails: the disk is full."""
    raise NO_SPACE


async def test_the_first_run_copies_each_database(
    backups: Backups, clock: FakeClock, folder: Path
) -> None:
    await start(backups, clock)

    assert names(folder) == [f'kcpc.db.{FIRST}.bak', f'user.db.{FIRST}.bak']
    copy = folder / f'kcpc.db.{FIRST}.bak'
    assert check_copy(copy) == LATEST
    assert check_copy(copy, expected_version=LATEST) == LATEST


async def test_a_copy_a_day_at_the_same_hour_and_the_newest_7_are_kept(
    backups: Backups, clock: FakeClock, folder: Path
) -> None:
    await start(backups, clock)

    await clock.advance(10 * DAY)

    days = [f'202610{day:02}T120000Z' for day in range(5, 12)]
    assert KEEP == 7
    assert names(folder) == [
        *(f'kcpc.db.{day}.bak' for day in days),
        *(f'user.db.{day}.bak' for day in days),
    ]


async def test_a_copy_made_late_in_the_hour_moves_to_the_hour(
    kcpc_db: Database, clock: FakeClock, folder: Path
) -> None:
    await clock.advance(timedelta(minutes=17))
    backups = Backups([kcpc_db], clock)
    await start(backups, clock)
    try:
        await clock.advance(2 * DAY)
    finally:
        await backups.stop()

    assert names(folder) == [
        'kcpc.db.20261001T121700Z.bak',
        'kcpc.db.20261002T120000Z.bak',
        'kcpc.db.20261003T120000Z.bak',
    ]


async def test_a_restart_within_a_day_copies_nothing_and_after_a_day_at_once(
    kcpc_db: Database, clock: FakeClock, folder: Path
) -> None:
    first = Backups([kcpc_db], clock)
    await start(first, clock)
    await first.stop()

    await clock.advance(20 * HOUR)
    second = Backups([kcpc_db], clock)
    await start(second, clock)
    await second.stop()
    assert names(folder) == [f'kcpc.db.{FIRST}.bak']

    await clock.advance(5 * HOUR)
    third = Backups([kcpc_db], clock)
    await start(third, clock)
    await third.stop()
    assert names(folder) == [
        f'kcpc.db.{FIRST}.bak',
        'kcpc.db.20261002T130000Z.bak',
    ]


async def test_back_up_now_reports_each_copy(backups: Backups, folder: Path) -> None:
    results = await backups.back_up_now()

    assert [(result.name, result.error) for result in results] == [
        ('kcpc.db', None),
        ('user.db', None),
    ]
    copy = results[0].copy
    assert copy is not None
    assert copy.path == folder / f'kcpc.db.{FIRST}.bak'
    assert copy.taken_at == CLOCK_START
    assert copy.size == copy.path.stat().st_size > 0


async def test_a_failing_database_warns_once_until_it_is_copied_again(
    backups: Backups,
    user_db: Database,
    clock: FakeClock,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings: Callable[[], list[str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    first_warning = (
        'Could not back up user.db: OSError: [Errno 28] No space left on device. '
        'The bot tries again every hour; it has no copy yet'
    )

    with monkeypatch.context() as failing:
        failing.setattr(user_db, 'backup_to', no_space)
        await start(backups, clock)
        await clock.advance(5 * HOUR)

    assert warnings() == [first_warning]
    assert 'Could not back up user.db again (6 failures in a row)' in caplog.text
    # The other database is copied all the same.
    assert names(folder) == [f'kcpc.db.{FIRST}.bak']

    await clock.advance(HOUR)
    assert 'Backed up user.db again, after 6 failed attempts' in caplog.text
    assert names(folder) == [f'kcpc.db.{FIRST}.bak', 'user.db.20261001T180000Z.bak']

    # A new run of failures warns again, once.
    monkeypatch.setattr(user_db, 'backup_to', no_space)
    await clock.advance(2 * DAY)
    assert warnings() == [
        first_warning,
        'Could not back up user.db: OSError: [Errno 28] No space left on device. '
        'The bot tries again every hour; its newest copy is 1d old',
    ]


async def test_failing_until_late_still_warns_once(
    backups: Backups,
    user_db: Database,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    warnings: Callable[[], list[str]],
) -> None:
    monkeypatch.setattr(user_db, 'backup_to', no_space)

    await start(backups, clock)
    await clock.advance(3 * DAY)

    assert len(warnings()) == 1
    assert [status.late for status in backups.status()] == [False, True]


async def test_a_copy_that_hangs_warns_once_that_it_is_late(
    kcpc_db: Database,
    clock: FakeClock,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings: Callable[[], list[str]],
) -> None:
    release = asyncio.Event()
    backup_to = kcpc_db.backup_to

    async def hanging(dest: Path) -> None:
        await release.wait()
        await backup_to(dest)

    monkeypatch.setattr(kcpc_db, 'backup_to', hanging)
    backups = Backups([kcpc_db], clock)
    # The copy job hangs, so only the watch job sleeps.
    await start(backups, clock, sleepers=1)
    try:
        await clock.advance(26 * HOUR)
        assert warnings() == []
        await clock.advance(HOUR)
        assert warnings() == [
            'There is no copy of kcpc.db yet, 1d 2h after the bot started: '
            'copying it may be stuck'
        ]
        await clock.advance(2 * DAY)
        assert len(warnings()) == 1
    finally:
        release.set()
        await backups.stop()
    # The copy in progress finished before the jobs stopped.
    assert names(folder) == [f'kcpc.db.{FIRST}.bak']


async def test_a_late_copy_names_the_age_of_the_newest(
    kcpc_db: Database,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
    warnings: Callable[[], list[str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = asyncio.Event()
    backup_to = kcpc_db.backup_to

    async def hanging(dest: Path) -> None:
        await release.wait()
        await backup_to(dest)

    backups = Backups([kcpc_db], clock)
    await start(backups, clock)
    monkeypatch.setattr(kcpc_db, 'backup_to', hanging)
    try:
        await clock.advance(27 * HOUR)
    finally:
        release.set()
        await backups.stop()

    assert warnings() == [
        'The newest copy of kcpc.db is 1d 2h old, though one is made every day: '
        'copying it may be stuck'
    ]
    # Once the copy is done, it says so.
    assert 'Backed up kcpc.db, whose copy was late' in caplog.text
    assert 'failed attempts' not in caplog.text


async def test_a_copy_that_fails_its_check_is_not_kept(
    backups: Backups,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    warnings: Callable[[], list[str]],
) -> None:
    def failing_check(path: Path, *, expected_version: int | None = None) -> int:
        raise BackupError(f'{path.name} fails its integrity check: page 2 is bad')

    monkeypatch.setattr(backups_module, 'check_copy', failing_check)

    results = await backups.back_up_now()

    assert [result.error for result in results] == [
        f'BackupError: kcpc.db.{FIRST}.partial fails its integrity check: '
        'page 2 is bad',
        f'BackupError: user.db.{FIRST}.partial fails its integrity check: '
        'page 2 is bad',
    ]
    assert names(folder) == []
    assert len(warnings()) == 2  # one for each database


async def test_a_copy_of_another_version_is_refused(
    kcpc_db: Database, tmp_path: Path
) -> None:
    copy = tmp_path / 'copy.db'
    await kcpc_db.backup_to(copy)

    with pytest.raises(BackupError, match=f'schema version {LATEST}, not 3'):
        check_copy(copy, expected_version=3)


@pytest.mark.parametrize(
    'content',
    [b'', b'not a database' * 100, b'SQLite format 3\x00' + b'\xff' * 2000],
    ids=['empty', 'text', 'damaged'],
)
def test_a_file_that_is_no_sound_database_fails_the_check(
    tmp_path: Path, content: bytes
) -> None:
    path = tmp_path / 'copy.db'
    path.write_bytes(content)

    with pytest.raises(BackupError, match=r'^copy\.db '):
        check_copy(path)


def test_a_file_that_fails_the_integrity_check_is_refused(tmp_path: Path) -> None:
    # It opens, but its index says x where the table holds -x.
    path = tmp_path / 'copy.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE t (x)')
        conn.execute('CREATE INDEX i ON t (x)')
        conn.executemany('INSERT INTO t VALUES (?)', [(n,) for n in range(50)])
        conn.commit()
        conn.execute('PRAGMA writable_schema = ON')
        conn.execute(
            "UPDATE sqlite_master SET sql = 'CREATE INDEX i ON t (-x)' WHERE name = 'i'"
        )
        conn.commit()

    with pytest.raises(
        BackupError, match=r'^copy\.db fails its integrity check: .*index i'
    ):
        check_copy(path)


async def test_a_folder_that_cant_be_listed_is_one_failure_with_one_warning(
    backups: Backups,
    clock: FakeClock,
    folder: Path,
    warnings: Callable[[], list[str]],
) -> None:
    folder.write_bytes(b'')  # a file where the folder should be

    await start(backups, clock)
    await clock.advance(DAY)

    assert [message.split(':')[0] for message in warnings()] == [
        'Could not back up kcpc.db',
        'Could not back up user.db',
    ]
    assert all(message.endswith("its copies can't be listed") for message in warnings())
    assert [result.copy for result in await backups.back_up_now()] == [None, None]
    assert [(status.name, status.last_copy) for status in backups.status()] == [
        ('kcpc.db', None),
        ('user.db', None),
    ]
    assert all(
        status.error is not None and status.error.startswith("Can't list ")
        for status in backups.status()
    )
    assert len(warnings()) == 2


async def test_copies_made_on_demand_never_push_out_the_daily_ones(
    kcpc_db: Database, clock: FakeClock, folder: Path
) -> None:
    backups = Backups([kcpc_db], clock)
    await start(backups, clock)
    try:
        await clock.advance(6 * DAY)  # a copy a day, the 1st to the 7th
        for _ in range(8):
            await clock.advance(timedelta(minutes=5))
            await backups.back_up_now()
    finally:
        await backups.stop()

    stamps = [name.split('.')[2] for name in names(folder)]
    # The 7 newest, all from today, and the last of each earlier day.
    assert stamps == [
        *(f'202610{day:02}T120000Z' for day in range(1, 7)),
        *(f'20261007T12{minute:02}00Z' for minute in range(10, 41, 5)),
    ]


async def test_only_this_databases_daily_copies_are_deleted(
    kcpc_db: Database, clock: FakeClock, tmp_path: Path, folder: Path
) -> None:
    folder.mkdir()
    old_days = [f'202609{day:02}T120000Z' for day in range(1, 11)]
    others = [
        *(folder / f'user.db.{day}.bak' for day in old_days),
        folder / 'notes.txt',
        folder / 'kcpc.db.bak',
        tmp_path / 'kcpc.db.v3.bak',
    ]
    for path in [*(folder / f'kcpc.db.{day}.bak' for day in old_days), *others]:
        path.write_bytes(b'')

    await Backups([kcpc_db], clock).back_up_now()

    assert all(path.exists() for path in others)
    assert sorted(path.name for path in folder.glob('kcpc.db.2*')) == [
        *(f'kcpc.db.{day}.bak' for day in old_days[-6:]),
        f'kcpc.db.{FIRST}.bak',
    ]


async def test_a_copy_left_unfinished_is_removed(
    kcpc_db: Database, clock: FakeClock, folder: Path
) -> None:
    folder.mkdir()
    unfinished = [
        'kcpc.db.20260930T120000Z.partial',
        'kcpc.db.20260930T120000Z.partial-journal',
        'kcpc.db.20260930T120000Z.partial-wal',
        'kcpc.db.20260930T120000Z.partial-shm',
    ]
    for name in [*unfinished, 'user.db.20260930T120000Z.partial']:
        (folder / name).write_bytes(b'')

    await Backups([kcpc_db], clock).back_up_now()

    assert names(folder) == [f'kcpc.db.{FIRST}.bak', 'user.db.20260930T120000Z.partial']


async def test_jobs_lists_the_copy_and_watch_jobs_for_meta_tasks(
    backups: Backups, clock: FakeClock
) -> None:
    assert [(job.name, job.running, job.last_slot) for job in backups.jobs()] == [
        ('backups.copy', False, None),
        ('backups.watch', False, None),
    ]

    await start(backups, clock)

    copy, watch = backups.jobs()
    # The first copy ran at once; both now wait for their next slot.
    assert (copy.name, copy.last_slot is not None, copy.failures) == (
        'backups.copy',
        True,
        0,
    )
    assert watch.name == 'backups.watch'
    assert copy.next_run is not None and watch.next_run is not None


async def test_a_failed_copy_is_not_a_failure_of_the_copy_job(
    backups: Backups,
    user_db: Database,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # It counts for its database: a warning, and late on /kcpc status. The
    # job itself ran as it should, so ;meta tasks shows no failure.
    monkeypatch.setattr(user_db, 'backup_to', no_space)
    await start(backups, clock)
    await clock.advance(HOUR)

    copy, _ = backups.jobs()
    assert copy.last_slot is not None
    assert (copy.failures, copy.last_error) == (0, None)


async def test_status_shows_the_newest_copy_and_whether_it_is_late(
    kcpc_db: Database, clock: FakeClock
) -> None:
    backups = Backups([kcpc_db], clock)
    assert backups.status() == [BackupStatus('kcpc.db', None, late=False)]

    await backups.back_up_now()
    await clock.advance(26 * HOUR)
    assert backups.status() == [BackupStatus('kcpc.db', CLOCK_START, late=False)]

    await clock.advance(timedelta(seconds=1))
    assert backups.status() == [BackupStatus('kcpc.db', CLOCK_START, late=True)]


async def test_no_copy_since_the_start_is_late_after_a_day(
    kcpc_db: Database,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(kcpc_db, 'backup_to', no_space)
    backups = Backups([kcpc_db], clock)
    await start(backups, clock)
    try:
        await clock.advance(26 * HOUR)
        assert backups.status() == [BackupStatus('kcpc.db', None, late=False)]
        await clock.advance(HOUR)
        assert backups.status() == [BackupStatus('kcpc.db', None, late=True)]
    finally:
        await backups.stop()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
async def test_only_the_owner_may_read_the_copies(
    kcpc_db: Database, clock: FakeClock, tmp_path: Path, folder: Path
) -> None:
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    older = [folder / 'kcpc.db.20260930T120000Z.bak', tmp_path / 'kcpc.db.v1.bak']
    for path in older:
        path.write_bytes(b'')
        path.chmod(0o644)

    await Backups([kcpc_db], clock).back_up_now()

    assert mode(folder) == 0o700
    assert mode(folder / f'kcpc.db.{FIRST}.bak') == 0o600
    assert [mode(path) for path in older] == [0o600, 0o600]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
async def test_a_new_folder_is_private(
    kcpc_db: Database, clock: FakeClock, folder: Path
) -> None:
    await Backups([kcpc_db], clock).back_up_now()

    assert mode(folder) == 0o700


async def test_a_database_in_memory_is_not_copied(clock: FakeClock) -> None:
    db = await open_database(':memory:')
    backups = Backups([db], clock)

    assert await backups.back_up_now() == []
    assert backups.status() == []


async def test_stop_waits_for_a_copy_in_progress(
    backups: Backups,
    kcpc_db: Database,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    backup_to = kcpc_db.backup_to

    async def slow(dest: Path) -> None:
        started.set()
        await release.wait()
        await backup_to(dest)

    monkeypatch.setattr(kcpc_db, 'backup_to', slow)
    copying = asyncio.create_task(backups.back_up_now())
    await started.wait()
    stopping = asyncio.create_task(backups.stop())
    await asyncio.sleep(0.01)
    assert not stopping.done()

    release.set()
    results = await copying
    await stopping

    assert [result.error for result in results] == [None, None]
    assert names(folder) == [f'kcpc.db.{FIRST}.bak', f'user.db.{FIRST}.bak']
