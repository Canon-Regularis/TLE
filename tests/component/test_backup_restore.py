"""Tests for putting a copy of a database back: tle.kcpc.core.backups.restore,
and python -m tle.restore.
"""

import logging
import os
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tle.kcpc.core.backups import Backups, database_for, restore
from tle.kcpc.core.clock import FakeClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.errors import BackupError
from tle.restore import main as restore_main
from tle.util.db import user_migrations
from tle.util.db.user_db_conn import UserDbConn

NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
GUILD = 100


async def back_up(db: Database) -> Path:
    """A daily copy of ``db``, made now."""
    [result] = await Backups([db], FakeClock(NOW)).back_up_now()
    assert result.copy is not None, result.error
    return result.copy.path


def damage(path: Path) -> None:
    """Wipe the file's header, as a failing disk might."""
    with open(path, 'r+b') as file:
        file.write(bytes(100))


def make_database(path: Path, *names: str) -> None:
    """A database at ``path`` with an ``item`` table holding ``names``."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE item (name TEXT)')
        conn.executemany('INSERT INTO item VALUES (?)', [(name,) for name in names])
        conn.commit()


def items(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [name for (name,) in conn.execute('SELECT name FROM item')]


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_a_damaged_user_db_comes_back_from_its_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / 'db' / 'user.db'
    user_db = UserDbConn(str(path))
    await user_db.connect()
    try:
        await user_db.handles.set_handle(1, GUILD, 'tourist')
        copy = await back_up(user_db.database)
        await user_db.handles.set_handle(2, GUILD, 'Petr')
    finally:
        await user_db.close()

    damage(path)
    with pytest.raises(sqlite3.DatabaseError):
        await UserDbConn(str(path)).connect()

    assert restore_main([str(copy)]) == 0

    restored = UserDbConn(str(path))
    await restored.connect()
    try:
        assert await restored.handles.get_handle(1, GUILD) == 'tourist'
        # Written after the copy, so lost.
        assert await restored.handles.get_handle(2, GUILD) is None
    finally:
        await restored.close()
    [kept] = path.parent.glob('user.db.replaced-*')
    assert kept.read_bytes()[:100] == bytes(100)  # the damaged file, kept
    assert capsys.readouterr().out == (
        f'Restored {path} from {copy} '
        f'(schema version {len(user_migrations.MIGRATIONS)}).\n'
        f'Kept what it replaced as {kept}.\n'
        'Start the bot.\n'
    )


def test_the_old_wal_is_kept_beside_the_replaced_database(tmp_path: Path) -> None:
    database = tmp_path / 'kcpc.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    make_database(copy, 'copied')
    make_database(database, 'replaced')
    replaced = database.read_bytes()
    for suffix in ('-wal', '-shm'):
        (tmp_path / f'kcpc.db{suffix}').write_bytes(f'old{suffix}'.encode())

    restored = restore(copy, database, now=NOW)

    # Checked before anything opens a database here: SQLite takes up a -wal
    # file it finds beside a database, whatever the database's mode.
    kept = tmp_path / 'kcpc.db.replaced-20261001T120000Z'
    assert restored.kept == (
        kept,
        tmp_path / 'kcpc.db.replaced-20261001T120000Z-wal',
        tmp_path / 'kcpc.db.replaced-20261001T120000Z-shm',
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        'kcpc.db',
        'kcpc.db.replaced-20261001T120000Z',
        'kcpc.db.replaced-20261001T120000Z-shm',
        'kcpc.db.replaced-20261001T120000Z-wal',
        'kcpc.db.v1.bak',
    ]
    assert kept.read_bytes() == replaced
    assert (tmp_path / 'kcpc.db.replaced-20261001T120000Z-wal').read_bytes() == (
        b'old-wal'
    )
    assert (tmp_path / 'kcpc.db.replaced-20261001T120000Z-shm').read_bytes() == (
        b'old-shm'
    )
    assert items(database) == ['copied']


def test_a_copy_marked_as_wal_is_restored_as_one_file(tmp_path: Path) -> None:
    # Copies made before backup_to took them out of WAL keep the mark.
    source = tmp_path / 'source.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('CREATE TABLE item (name TEXT)')
        conn.execute("INSERT INTO item VALUES ('copied')")
        conn.commit()
        with closing(sqlite3.connect(copy)) as target:
            conn.backup(target)
    assert copy.read_bytes()[18:20] == b'\x02\x02'

    restored = restore(copy, tmp_path / 'kcpc.db', now=NOW)

    assert restored.kept == ()  # there was no database
    assert (tmp_path / 'kcpc.db').read_bytes()[18:20] == b'\x01\x01'
    assert items(tmp_path / 'kcpc.db') == ['copied']


def test_a_damaged_copy_is_refused_and_the_database_left_alone(
    tmp_path: Path,
) -> None:
    database = tmp_path / 'kcpc.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    make_database(copy, 'copied')
    make_database(database, 'kept')
    damage(copy)
    before = database.read_bytes()

    with pytest.raises(BackupError, match=r'^kcpc\.db\.v1\.bak is not a readable'):
        restore(copy, database, now=NOW)

    assert database.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        'kcpc.db',
        'kcpc.db.v1.bak',
    ]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_only_the_owner_may_read_the_restored_and_the_kept_files(
    tmp_path: Path,
) -> None:
    database = tmp_path / 'kcpc.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    make_database(copy, 'copied')
    make_database(database, 'replaced')
    database.chmod(0o644)

    restored = restore(copy, database, now=NOW)

    assert (mode(database), mode(restored.kept[0])) == (0o600, 0o600)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_only_the_owner_may_read_the_side_files_moved_aside(
    tmp_path: Path,
) -> None:
    database = tmp_path / 'kcpc.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    make_database(copy, 'copied')
    make_database(database, 'replaced')
    for suffix in ('-wal', '-shm'):
        side = tmp_path / f'kcpc.db{suffix}'
        side.write_bytes(b'')
        side.chmod(0o644)

    restored = restore(copy, database, now=NOW)

    moved = [path for path in restored.kept if path.name.endswith(('-wal', '-shm'))]
    assert len(moved) == 2
    assert [mode(path) for path in moved] == [0o600, 0o600]


def test_a_wal_left_without_its_database_is_moved_aside(tmp_path: Path) -> None:
    # The bot was killed, leaving user.db-wal, and user.db was then deleted.
    database = tmp_path / 'user.db'
    copy = tmp_path / 'user.db.v1.bak'
    make_database(copy, 'copied')
    with closing(sqlite3.connect(database)) as conn:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('CREATE TABLE item (name TEXT)')
        conn.execute("INSERT INTO item VALUES ('lost')")
        conn.commit()
        wal = (tmp_path / 'user.db-wal').read_bytes()
    (tmp_path / 'user.db-wal').write_bytes(wal)  # closing removed it
    database.unlink()

    restored = restore(copy, database, now=NOW)

    assert restored.kept == (tmp_path / 'user.db.replaced-20261001T120000Z-wal',)
    assert not (tmp_path / 'user.db-wal').exists()
    assert items(database) == ['copied']


@pytest.mark.parametrize(
    ('copy', 'database'),
    [
        ('data/db/backups/user.db.20261001T120000Z.bak', 'data/db/user.db'),
        ('data/db/backups/kcpc.db.20261001T120000Z.bak', 'data/db/kcpc.db'),
        ('data/db/user.db.v1.bak', 'data/db/user.db'),
        ('elsewhere/kcpc.db.v12.bak', 'elsewhere/kcpc.db'),
    ],
)
def test_a_copys_name_says_which_database_it_restores(copy: str, database: str) -> None:
    assert database_for(Path(copy)) == Path(database)


@pytest.mark.parametrize(
    'copy',
    [
        'data/db/user.db',
        'data/db/user.db.bak',
        # A daily copy outside the backups folder.
        'data/db/user.db.20261001T120000Z.bak',
        'data/db/backups/user.db.20261001T120000Z.partial',
    ],
)
def test_a_file_not_named_as_a_copy_is_refused(copy: str) -> None:
    with pytest.raises(BackupError, match='is not named as a copy of a database'):
        database_for(Path(copy))


def test_the_command_says_why_it_restored_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / 'kcpc.db.v1.bak'
    unnamed = tmp_path / 'copy.db'
    make_database(unnamed, 'copied')

    assert restore_main([str(unnamed)]) == 1
    assert restore_main([str(missing)]) == 1

    out, err = capsys.readouterr()
    assert out == ''
    assert err.splitlines() == [
        'Not restored: copy.db is not named as a copy of a database: expected '
        'backups/<name>.<time>.bak or <name>.v<N>.bak',
        'Not restored: kcpc.db.v1.bak is not a readable database: unable to open '
        'database file',
    ]
    assert sorted(path.name for path in tmp_path.iterdir()) == ['copy.db']


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_a_side_file_whose_mode_cant_change_is_still_moved_aside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # As for a -wal another account owns: it can be moved, not chmodded.
    database = tmp_path / 'kcpc.db'
    copy = tmp_path / 'kcpc.db.v1.bak'
    make_database(copy, 'copied')
    make_database(database, 'replaced')
    (tmp_path / 'kcpc.db-wal').write_bytes(b'')
    chmod = os.chmod

    def refuse_side_files(path: object, mode: int) -> None:
        if str(path).endswith('-wal'):
            raise PermissionError(1, 'Operation not permitted')
        chmod(path, mode)  # type: ignore[arg-type]

    monkeypatch.setattr(os, 'chmod', refuse_side_files)
    with caplog.at_level(logging.WARNING):
        restored = restore(copy, database, now=NOW)

    moved = tmp_path / 'kcpc.db.replaced-20261001T120000Z-wal'
    assert moved in restored.kept
    assert moved.exists()
    assert not (tmp_path / 'kcpc.db-wal').exists()
    assert not (tmp_path / 'kcpc.db.restoring').exists()
    assert items(database) == ['copied']
    assert [r.getMessage().split(',')[0] for r in caplog.records] == [
        f'Could not make {moved} private'
    ]
