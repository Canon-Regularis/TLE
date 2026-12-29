"""Tests for the migrations of user.db and cache.db (tle.util.db.user_migrations
and cache_migrations), run by KCPC's runner.

Three kinds of file open as one, each frozen in tests/fixtures: one made
before the custom-emoji starboards, one made by the code just before versions,
and a new one.
"""

import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.dbfaults import fails_cleanly_at_every_statement
from tle import constants
from tle.kcpc.core.db import Database
from tle.kcpc.core.errors import MigrationError
from tle.kcpc.core.migrations import Migration, migrate, schema_version
from tle.util import codeforces_api as cf, codeforces_common as cf_common
from tle.util.db import cache_migrations, user_migrations
from tle.util.db.cache_db_conn import CacheDbConn
from tle.util.db.user_db_conn import UserDbConn, namedtuple_factory

FIXTURES = Path(__file__).parents[1] / 'fixtures'
USER_DB_BEFORE_V1_STARBOARDS = FIXTURES / 'user_db_before_v1_starboards.sql'
USER_DB_BEFORE_VERSIONS = FIXTURES / 'user_db_before_versions.sql'
CACHE_DB_BEFORE_VERSIONS = FIXTURES / 'cache_db_before_versions.sql'
STAR = constants._DEFAULT_STAR
GUILD = '100'
OLD_TABLES = {'starboard', 'starboard_message'}
USER_LATEST = len(user_migrations.MIGRATIONS)
CACHE_LATEST = len(cache_migrations.MIGRATIONS)


def schema(path: Path) -> dict[str, Any]:
    """The file's schema, as SQLite reports it: two files that compare equal
    have the same tables, columns, keys, indexes, triggers and views, however
    their SQL was written.
    """
    with closing(sqlite3.connect(path)) as conn:
        entries = conn.execute(
            'SELECT type, name, sql FROM sqlite_master ORDER BY type, name'
        ).fetchall()
        shape: dict[str, Any] = {}
        for kind, name, sql in entries:
            if kind == 'table':
                shape[name] = {
                    'columns': conn.execute(f'PRAGMA table_xinfo("{name}")').fetchall(),
                    'foreign keys': conn.execute(
                        f'PRAGMA foreign_key_list("{name}")'
                    ).fetchall(),
                    'indexes': sorted(
                        (
                            index,
                            unique,
                            origin,
                            partial,
                            conn.execute(f'PRAGMA index_xinfo("{index}")').fetchall(),
                        )
                        for _, index, unique, origin, partial in conn.execute(
                            f'PRAGMA index_list("{name}")'
                        )
                    ),
                    'autoincrement': 'AUTOINCREMENT' in (sql or '').upper(),
                }
            elif kind in ('trigger', 'view'):
                shape[f'{kind} {name}'] = re.sub(r'\s+', ' ', sql)
        return shape


def contents(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table, in an order of their own; schema_version
    aside.
    """
    with closing(sqlite3.connect(path)) as conn:
        tables = [
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
            if name != 'schema_version'
        ]
        return {
            table: sorted(conn.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr)
            for table in tables
        }


# The Discord IDs of each table: integers from migration 11 on.
DISCORD_IDS = {
    'user_handle': ('user_id', 'guild_id'),
    'challenge': ('user_id', 'guild_id'),
    'user_challenge': ('user_id',),
    'reminder': ('guild_id', 'channel_id', 'role_id'),
    'rankup': ('guild_id', 'channel_id'),
    'auto_role_update': ('guild_id',),
    'rated_vcs': ('guild_id', 'standings_message_id', 'results_channel_id'),
    'rated_vc_users': ('user_id',),
    'rated_vc_settings': ('guild_id', 'channel_id'),
    'starboard_config_v1': ('guild_id', 'channel_id'),
    'starboard_emoji_v1': ('guild_id',),
    'starboard_message_v1': (
        'original_msg_id',
        'starboard_msg_id',
        'guild_id',
        'starboard_channel_id',
    ),
    'starboard_settings_v1': ('guild_id',),
    'access_settings': ('guild_id',),
    'bot_role': ('guild_id', 'role_id'),
    'rank_update': ('guild_id',),
    'trust_referral': ('guild_id', 'referrer_id', 'target_id'),
    'duelist': ('user_id',),
    'duel': ('challenger', 'challengee', 'draw_offered_by', 'guild_id'),
}


def column_names(path: Path, table: str) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def with_integer_ids(
    path: Path, rows: dict[str, list[tuple[Any, ...]]]
) -> dict[str, list[tuple[Any, ...]]]:
    """``rows`` of the file at ``path``, its tables by name, with each Discord
    ID that is text made the integer it holds.
    """
    converted = {}
    for table, table_rows in rows.items():
        ids = DISCORD_IDS.get(table, ())
        places = [n for n, name in enumerate(column_names(path, table)) if name in ids]
        converted[table] = sorted(
            (
                tuple(
                    int(value) if n in places and isinstance(value, str) else value
                    for n, value in enumerate(row)
                )
                for row in table_rows
            ),
            key=repr,
        )
    return converted


def version_of(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute('SELECT MAX(version) FROM schema_version').fetchone()[0]


def load(fixture: Path, path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(fixture.read_text())


def make_user_db(kind: str, path: Path) -> None:
    """A user.db of ``kind``: 'old' (before the _v1 starboards), 'unversioned'
    (just before versions) or 'new' (no file).
    """
    if kind == 'old':
        load(USER_DB_BEFORE_V1_STARBOARDS, path)
    elif kind == 'unversioned':
        load(USER_DB_BEFORE_VERSIONS, path)


async def bare(path: Path, row_factory: Any = namedtuple_factory) -> Database:
    return await Database.open(
        path, synchronous='NORMAL', foreign_keys=False, row_factory=row_factory
    )


async def open_and_close(conn: UserDbConn | CacheDbConn) -> None:
    await conn.connect()
    await conn.close()


@pytest.fixture
async def new_user_schema(tmp_path: Path) -> dict[str, Any]:
    path = tmp_path / 'new' / 'user.db'
    await open_and_close(UserDbConn(str(path)))
    return schema(path)


# Every file opens with the same schema


@pytest.mark.parametrize('kind', ['old', 'unversioned', 'new'])
async def test_every_user_db_opens_with_the_same_schema(
    tmp_path: Path, new_user_schema: dict[str, Any], kind: str
) -> None:
    path = tmp_path / 'user.db'
    make_user_db(kind, path)

    await open_and_close(UserDbConn(str(path)))

    assert schema(path) == new_user_schema
    assert version_of(path) == USER_LATEST
    assert not OLD_TABLES & set(schema(path))


@pytest.mark.parametrize('kind', ['unversioned', 'new'])
async def test_every_cache_db_opens_with_the_same_schema(
    tmp_path: Path, kind: str
) -> None:
    new = tmp_path / 'new' / 'cache.db'
    await open_and_close(CacheDbConn(str(new)))
    path = tmp_path / 'cache.db'
    if kind == 'unversioned':
        load(CACHE_DB_BEFORE_VERSIONS, path)

    await open_and_close(CacheDbConn(str(path)))

    assert schema(path) == schema(new)
    assert version_of(path) == CACHE_LATEST


# What a file keeps


async def test_a_user_db_from_before_versions_keeps_its_data(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    before = with_integer_ids(path, contents(path))

    await open_and_close(UserDbConn(str(path)))

    # The tables the migrations added are empty, but for when rank updates
    # were first recorded; the IDs are integers.
    after = contents(path)
    started = after.pop('rank_update_start')
    assert after == {**before, 'bot_role': [], 'rank_update': [], 'trust_referral': []}
    assert len(started) == 1
    cache_path = tmp_path / 'cache.db'
    load(CACHE_DB_BEFORE_VERSIONS, cache_path)
    before = contents(cache_path)
    await open_and_close(CacheDbConn(str(cache_path)))
    assert contents(cache_path) == before


async def test_an_old_user_db_keeps_its_data(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_V1_STARBOARDS, path)

    db = UserDbConn(str(path))
    await db.connect()
    try:
        assert await db.handles.get_handle(1, int(GUILD)) == 'tourist'
        assert await db.duels.get_duel_rating(1) == 1600
        # The old starboard, in the tables of today's.
        assert await db.starboard.get_starboard_emojis(int(GUILD)) == [STAR]
        assert await db.starboard.get_starboard_entry(GUILD, STAR) == (
            200,
            5,
            constants._DEFAULT_COLOR,
        )
        assert await db.starboard.get_starboard_reposts(11) == [(STAR, 12, None)]
    finally:
        await db.close()


def add_old_starboard_tables(path: Path) -> None:
    """The old starboard tables, full, as a file made before the _v1
    starboards still has them: the code never removed them.
    """
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            'CREATE TABLE starboard (guild_id TEXT PRIMARY KEY, channel_id TEXT);'
            'CREATE TABLE starboard_message (original_msg_id TEXT PRIMARY KEY,'
            ' starboard_msg_id TEXT, guild_id TEXT);'
            f"INSERT INTO starboard VALUES ('{GUILD}', '999');"
            f"INSERT INTO starboard_message VALUES ('77', '78', '{GUILD}');"
        )


async def test_a_starboard_deleted_before_the_upgrade_stays_deleted(
    tmp_path: Path,
) -> None:
    # The file of a server that deleted its starboard: the old tables are
    # full, the _v1 ones empty. The old code copied the old starboard back at
    # every start.
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    add_old_starboard_tables(path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            'DELETE FROM starboard_config_v1; DELETE FROM starboard_emoji_v1;'
        )
        conn.commit()

    db = UserDbConn(str(path))
    await db.connect()
    try:
        assert await db.starboard.get_starboard_emojis(int(GUILD)) == []
        assert await db.starboard.get_starboard_reposts(77) == []
    finally:
        await db.close()
    assert not OLD_TABLES & set(schema(path))


async def test_a_starboard_kept_is_not_copied_over_again(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    add_old_starboard_tables(path)

    db = UserDbConn(str(path))
    await db.connect()
    try:
        # As the server set it, not as the old table had it.
        assert await db.starboard.get_starboard_emojis(int(GUILD)) == ['star']
        assert await db.starboard.get_starboard_entry(GUILD, 'star') == (
            200,
            3,
            0x123456,
        )
    finally:
        await db.close()


async def test_a_starboard_deleted_after_the_upgrade_stays_deleted(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_V1_STARBOARDS, path)
    db = UserDbConn(str(path))
    await db.connect()
    await db.starboard.delete_starboard_emoji(GUILD, STAR)
    await db.close()

    await db.connect()
    try:
        assert await db.starboard.get_starboard_emojis(int(GUILD)) == []
    finally:
        await db.close()


async def test_reposts_made_before_their_channel_was_kept_stay(tmp_path: Path) -> None:
    # A file without a version whose repost table has no channel column yet.
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            'DROP TABLE starboard_message_v1;'
            'CREATE TABLE starboard_message_v1 (original_msg_id TEXT, '
            'starboard_msg_id TEXT, guild_id TEXT, emoji TEXT, '
            'PRIMARY KEY (original_msg_id, emoji));'
            "INSERT INTO starboard_message_v1 VALUES ('11', '12', '100', 'star');"
        )

    db = UserDbConn(str(path))
    await db.connect()
    try:
        assert await db.starboard.get_starboard_reposts(11) == [('star', 12, None)]
        await db.starboard.add_starboard_message(21, 22, 100, 'star', 23)
        assert await db.starboard.get_starboard_reposts(21) == [('star', 22, 23)]
    finally:
        await db.close()


# The copy before an upgrade


@pytest.mark.parametrize('kind', ['old', 'unversioned'])
async def test_a_user_db_without_a_version_is_copied_first(
    tmp_path: Path, kind: str
) -> None:
    path = tmp_path / 'user.db'
    make_user_db(kind, path)
    before = (schema(path), contents(path))

    await open_and_close(UserDbConn(str(path)))

    backup = tmp_path / 'user.db.v0.bak'
    assert (schema(backup), contents(backup)) == before


async def test_a_user_db_is_copied_before_each_upgrade(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    db = await bare(path)
    await migrate(db, user_migrations.MIGRATIONS[:1])
    await db.close()
    before = (schema(path), contents(path))

    await open_and_close(UserDbConn(str(path)))

    backup = tmp_path / 'user.db.v1.bak'
    assert (schema(backup), contents(backup)) == before
    assert version_of(backup) == 1


async def test_a_new_or_current_user_db_is_not_copied(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    await open_and_close(UserDbConn(str(path)))  # new
    await open_and_close(UserDbConn(str(path)))  # already current
    assert list(tmp_path.glob('*.bak')) == []


async def test_a_cache_db_is_never_copied(tmp_path: Path) -> None:
    # It can be deleted and refilled.
    path = tmp_path / 'cache.db'
    load(CACHE_DB_BEFORE_VERSIONS, path)
    await open_and_close(CacheDbConn(str(path)))
    assert list(tmp_path.glob('*.bak')) == []


# A failed migration leaves the file as it was

# Migration 11 on a file with TEXT_ID_ROWS: the version read (2) and the table;
# the triggers and sequences read (3), the 3 triggers dropped; for each of the
# 17 tables its indexes and rows read, the new one dropped if there, made and
# filled, the old one dropped and the new renamed (7); the 9 indexes made
# again; the 3 triggers made again; the 2 sequences read, cleared and set (3
# each); the version row.
MIGRATION_11_STATEMENTS = 3 + 3 + 3 + 17 * 7 + 9 + 3 + 2 * 3 + 1


@pytest.mark.parametrize(
    ('make', 'migrations', 'statements'),
    [
        # The old file adds the channel column and copies the old starboard.
        ('old', user_migrations.MIGRATIONS[:1], 30),
        ('unversioned', user_migrations.MIGRATIONS[:1], 24),
        ('at version 1', user_migrations.MIGRATIONS[:2], 6),
        # The version read, then the table, 13 statements and the version row.
        ('at version 2', user_migrations.MIGRATIONS[:3], 17),
        # The version read, then the table; a look for each of the 2 columns,
        # each added, the expiry of pending duels, the index; the version row.
        ('at version 3', user_migrations.MIGRATIONS[:4], 10),
        # The same shape, with the 4 columns of rated vcs: those finished
        # marked posted, the index.
        ('at version 4', user_migrations.MIGRATIONS[:5], 14),
        # The table of the roles the bot gives.
        ('at version 5', user_migrations.MIGRATIONS[:6], 5),
        # The two tables of rank updates, and when they began.
        ('at version 6', user_migrations.MIGRATIONS[:7], 7),
        # A look for each of the 5 columns of challenges and duels, each added.
        ('at version 7', user_migrations.MIGRATIONS[:8], 14),
        # The same, with when members left rated vcs.
        ('at version 8', user_migrations.MIGRATIONS[:9], 6),
        # The table of referrals, and its 2 indexes.
        ('at version 9', user_migrations.MIGRATIONS[:10], 7),
        # The triggers and sequences read, then each of the 17 tables made
        # again (see MIGRATION_11_STATEMENTS), and the triggers and sequences
        # made again.
        ('at version 10', user_migrations.MIGRATIONS[:11], MIGRATION_11_STATEMENTS),
    ],
    ids=[
        '1 on an old file',
        '1 on a file just before versions',
        '2',
        '3',
        '4',
        '5',
        '6',
        '7',
        '8',
        '9',
        '10',
        '11',
    ],
)
async def test_a_failed_user_db_migration_leaves_the_file_as_it_was(
    tmp_path: Path, make: str, migrations: Any, statements: int
) -> None:
    path = tmp_path / 'user.db'
    if make.startswith('at version'):
        load(USER_DB_BEFORE_V1_STARBOARDS, path)
        db = await bare(path)
        done = int(make.split()[-1])
        await migrate(db, user_migrations.MIGRATIONS[:done])
        if done == 10:
            await fill_text_ids(db)
    else:
        make_user_db(make, path)
        db = await bare(path)
    try:

        async def upgrade() -> None:
            await migrate(db, migrations)

        assert await fails_cleanly_at_every_statement(db, upgrade) == statements
        assert await schema_version(db) == len(migrations)
    finally:
        await db.close()


@pytest.mark.parametrize(
    ('kind', 'migrations', 'statements'),
    [
        # The version read, then the table, 8 statements and the version row.
        ('unversioned', cache_migrations.MIGRATIONS[:1], 11),
        ('new', cache_migrations.MIGRATIONS[:1], 11),
        # The version read, then the table, 3 statements and the version row.
        ('at version 1', cache_migrations.MIGRATIONS[:2], 7),
        # The version read, then the table, 4 statements and the version row.
        ('at version 2', cache_migrations.MIGRATIONS[:3], 8),
    ],
    ids=['1 on a file just before versions', '1 on a new file', '2', '3'],
)
async def test_a_failed_cache_db_migration_leaves_the_file_as_it_was(
    tmp_path: Path, kind: str, migrations: Any, statements: int
) -> None:
    path = tmp_path / 'cache.db'
    if kind != 'new':
        load(CACHE_DB_BEFORE_VERSIONS, path)
    db = await bare(path, row_factory=None)
    try:
        if kind.startswith('at version '):
            done = int(kind.removeprefix('at version '))
            await migrate(db, cache_migrations.MIGRATIONS[:done])

        async def upgrade() -> None:
            await migrate(db, migrations)

        assert await fails_cleanly_at_every_statement(db, upgrade) == statements
        assert await schema_version(db) == len(migrations)
    finally:
        await db.close()


async def test_pending_challenges_get_the_expiry_they_had(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    db = await bare(path)
    try:
        await migrate(db, user_migrations.MIGRATIONS[:3])
        for challenger, status in ((1, 0), (3, 4), (5, 5)):  # pending, ongoing, done
            await db.execute(
                'INSERT INTO duel (challenger, challengee, issue_time, status)'
                ' VALUES (?, ?, 1000, ?)',
                (challenger, challenger + 1, status),
            )
    finally:
        await db.close()

    await open_and_close(UserDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            'SELECT status, expires_at, draw_offered_by FROM duel ORDER BY id'
        ).fetchall()
    # The 5 minutes a challenge had; nothing for the others.
    assert rows == [(0, 1300.0, None), (4, None, None), (5, None, None)]


async def test_challenges_and_duels_given_before_keep_no_server_or_handle(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    db = await bare(path)
    try:
        await migrate(db, user_migrations.MIGRATIONS[:7])
        await db.execute(
            'INSERT INTO challenge (user_id, issue_time, problem_name, contest_id,'
            " p_index, rating_delta, status) VALUES ('1', 1000, 'A', 1, 'A', 0, 1)"
        )
        await db.execute(
            'INSERT INTO duel (challenger, challengee, issue_time, status)'
            ' VALUES (1, 2, 1000, 4)'
        )
    finally:
        await db.close()

    await open_and_close(UserDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        challenge = conn.execute('SELECT guild_id, handle FROM challenge').fetchall()
        duels = conn.execute(
            'SELECT guild_id, challenger_handle, challengee_handle FROM duel'
        ).fetchall()
    # Judged as before, with the handle linked where it is claimed.
    assert challenge == [(None, None)]
    assert duels == [(None, None, None)]


async def test_members_of_rated_vcs_before_have_not_left(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    db = await bare(path)
    try:
        await migrate(db, user_migrations.MIGRATIONS[:8])
        await db.execute(
            'INSERT INTO rated_vcs (contest_id, start_time, finish_time, status,'
            " guild_id) VALUES (1, 0, 1, 0, '100')"
        )
        await db.execute("INSERT INTO rated_vc_users (vc_id, user_id) VALUES (1, '5')")
    finally:
        await db.close()

    await open_and_close(UserDbConn(str(path)))
    # Its migration can run again on the file.
    db = await bare(path)
    try:
        await user_migrations.MIGRATIONS[8].apply(db)
    finally:
        await db.close()

    with closing(sqlite3.connect(path)) as conn:
        members = conn.execute('SELECT user_id, left_at FROM rated_vc_users').fetchall()
    assert members == [(5, None)]


async def test_referrals_are_kept_from_migration_10(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    await open_and_close(UserDbConn(str(path)))
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            'INSERT INTO trust_referral (guild_id, referrer_id, target_id, '
            "referred_at) VALUES ('1', '2', '3', 4.0)"
        )
        conn.commit()

    # Its migration can run again on the file, and keeps what it holds.
    db = await bare(path)
    try:
        assert user_migrations.MIGRATIONS[9].version == 10
        await user_migrations.MIGRATIONS[9].apply(db)
    finally:
        await db.close()

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            'SELECT guild_id, referrer_id, target_id, referred_at FROM trust_referral'
        ).fetchall()
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE tbl_name = 'trust_referral' "
                "AND type = 'index'"
            )
        }
    assert rows == [(1, 2, 3, 4.0)]
    assert indexes == {'ix_trust_referral_referrer', 'ix_trust_referral_target'}


# Migration 11: every Discord ID an integer

# A row of each table with its IDs as text, as files kept them before
# migration 11, in the order of the table's columns; NULL where it may be.
TEXT_ID_ROWS: dict[str, list[tuple[Any, ...]]] = {
    'user_handle': [('11', '100', 'alice', 1), ('12', '100', 'bob', 0)],
    'challenge': [
        (7, '11', 10.0, None, 'A', 1, 'A', 5, 0, 100, 'alice'),
        (8, '12', 11.0, 12.0, 'B', 1, 'B', 5, 1, None, None),
    ],
    'user_challenge': [('11', 7, 10.0, 5, 1, 0)],
    'reminder': [('100', '300', '400', '[10]'), ('101', None, None, '[]')],
    'rankup': [('100', '301'), ('101', None)],
    'auto_role_update': [('100',)],
    'rated_vcs': [
        (3, 1, 0.0, 1.0, 1, '100', 2, '500', '302', '[]'),
        (4, 2, 0.0, 1.0, 0, None, None, None, None, None),
    ],
    'rated_vc_users': [(3, '11', 1500, None), (4, '12', None, 5.0)],
    'rated_vc_settings': [('100', '302'), ('101', None)],
    'starboard_config_v1': [('100', 'star', '200'), ('101', 'heart', None)],
    'starboard_emoji_v1': [('100', 'star', 3, 1193046)],
    'starboard_message_v1': [
        ('21', '22', '100', 'star', '200'),
        ('23', None, None, 'star', None),
    ],
    'starboard_settings_v1': [('100', 1)],
    'access_settings': [('100', '{}')],
    'bot_role': [('100', 'duel', '600')],
    'rank_update': [('100', 1, 5.0)],
    'trust_referral': [(1, '100', '11', '12', 5.0)],
}


async def fill_text_ids(db: Database, rows: Any = None) -> None:
    """``rows`` (TEXT_ID_ROWS unless given) in the file at version 10, with
    the sequences of challenges and rated vcs ahead of their highest ids, as
    a file whose newest rows were deleted has them.
    """
    for table, table_rows in (TEXT_ID_ROWS if rows is None else rows).items():
        for row in table_rows:
            marks = ', '.join('?' for _ in row)
            await db.execute(f'INSERT INTO "{table}" VALUES ({marks})', row)
    await db.execute("UPDATE sqlite_sequence SET seq = 40 WHERE name = 'challenge'")
    await db.execute("UPDATE sqlite_sequence SET seq = 9 WHERE name = 'rated_vcs'")


async def at_version_10(path: Path, rows: Any = None) -> None:
    """A file at version 10 at ``path``, with ``rows`` (TEXT_ID_ROWS unless
    given).
    """
    db = await bare(path)
    try:
        await migrate(db, user_migrations.MIGRATIONS[:10])
        await fill_text_ids(db, rows)
    finally:
        await db.close()


def kinds_of_ids(path: Path) -> set[str]:
    """What SQLite holds the Discord IDs of every row as: 'integer', or 'null'
    where one may be NULL.
    """
    with closing(sqlite3.connect(path)) as conn:
        return {
            kind
            for table, ids in DISCORD_IDS.items()
            for column in ids
            for (kind,) in conn.execute(f'SELECT typeof({column}) FROM "{table}"')
        }


def triggers_indexes_and_sequences(path: Path) -> Any:
    with closing(sqlite3.connect(path)) as conn:
        return (
            conn.execute(
                'SELECT type, name, tbl_name, sql FROM sqlite_master'
                " WHERE type IN ('index', 'trigger') ORDER BY name"
            ).fetchall(),
            conn.execute('SELECT * FROM sqlite_sequence ORDER BY name').fetchall(),
        )


async def test_every_discord_id_becomes_an_integer(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    await at_version_10(path)
    before = contents(path)
    assert kinds_of_ids(path) == {'text', 'integer', 'null'}

    await open_and_close(UserDbConn(str(path)))

    # Every row kept, as it was, but for its IDs.
    assert contents(path) == with_integer_ids(path, before)
    assert kinds_of_ids(path) == {'integer', 'null'}
    for table in TEXT_ID_ROWS:
        assert len(contents(path)[table]) == len(TEXT_ID_ROWS[table]), table


async def test_the_indexes_triggers_and_sequences_stay_as_they_were(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'user.db'
    await at_version_10(path)
    indexes, sequences = triggers_indexes_and_sequences(path)

    await open_and_close(UserDbConn(str(path)))

    # Those SQLite makes for a key are left out: a key of one integer column
    # is the table's rowid now, with no index of its own.
    named = [entry for entry in indexes if entry[3] is not None]
    after, sequences_after = triggers_indexes_and_sequences(path)
    assert [entry for entry in after if entry[3] is not None] == named
    # The next challenge and rated vc get ids never given before.
    assert sequences_after == sequences
    assert ('challenge', 40) in sequences and ('rated_vcs', 9) in sequences


async def test_the_rebuilt_tables_still_refuse_a_second_ongoing_rated_vc(
    tmp_path: Path,
) -> None:
    path = tmp_path / 'user.db'
    await at_version_10(path)
    await open_and_close(UserDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        # Member 12 is in the ongoing vc 4; member 11 in vc 3, finished.
        conn.execute('INSERT INTO rated_vcs (id, contest_id, status) VALUES (5, 9, 0)')
        busy = user_migrations.RATED_VC_BUSY
        with pytest.raises(sqlite3.IntegrityError, match=busy):
            conn.execute('INSERT INTO rated_vc_users (vc_id, user_id) VALUES (5, 12)')
        conn.execute('INSERT INTO rated_vc_users (vc_id, user_id) VALUES (5, 11)')
        with pytest.raises(sqlite3.IntegrityError, match=busy):
            conn.execute('UPDATE rated_vc_users SET vc_id = 4 WHERE vc_id = 3')
        with pytest.raises(sqlite3.IntegrityError, match=busy):
            conn.execute('UPDATE rated_vcs SET status = 0 WHERE id = 3')
        # A handle is still taken once in a server.
        with pytest.raises(
            sqlite3.IntegrityError, match='user_handle.guild_id, user_handle.handle'
        ):
            conn.execute("INSERT INTO user_handle VALUES (13, 100, 'alice', 1)")


@pytest.mark.parametrize(
    ('table', 'column'),
    [(table, column) for table in ('duel', 'duelist') for column in DISCORD_IDS[table]],
)
async def test_the_duel_tables_keep_the_integer_ids_they_had(
    tmp_path: Path, table: str, column: str
) -> None:
    # Never text, so migration 11 left them as they were.
    path = tmp_path / 'user.db'
    await open_and_close(UserDbConn(str(path)))
    with closing(sqlite3.connect(path)) as conn:
        columns = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    assert {row[1]: row[2] for row in columns}[column] == 'INTEGER'


@pytest.mark.parametrize(
    ('table', 'column'),
    [(table, column) for table in TEXT_ID_ROWS for column in DISCORD_IDS[table]],
)
async def test_every_discord_id_column_refuses_what_is_not_one(
    tmp_path: Path, table: str, column: str
) -> None:
    path = tmp_path / 'user.db'
    await open_and_close(UserDbConn(str(path)))
    names = column_names(path, table)
    with closing(sqlite3.connect(path)) as conn:
        columns = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        assert {row[1]: row[2] for row in columns}[column] == 'INTEGER'
        # A row it takes, but for this one ID.
        row = list(TEXT_ID_ROWS[table][0])
        marks = ', '.join('?' for _ in row)
        conn.execute(f'INSERT INTO "{table}" VALUES ({marks})', row)
        conn.execute(f'DELETE FROM "{table}"')
        row[names.index(column)] = 'u1'
        with pytest.raises(sqlite3.IntegrityError) as refused:
            conn.execute(f'INSERT INTO "{table}" VALUES ({marks})', row)
    keys = [row[1] for row in columns if row[5]]
    if keys == [column]:  # the rowid, which holds integers alone
        assert str(refused.value) == 'datatype mismatch'
    else:
        assert f'CHECK constraint failed: typeof({column})' in str(refused.value)


@pytest.mark.parametrize(
    'bad',
    ['u1', ' 11', '011', '+11', '11.0', '', '1e3', b'11', str(2**63)],
)
async def test_a_row_whose_id_is_not_one_is_logged_and_left_out(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: Any
) -> None:
    path = tmp_path / 'user.db'
    rows = {
        'user_handle': [('12', '100', 'petr', 1), (bad, '100', 'tourist', 1)],
        # A channel that may be NULL, but isn't an ID either.
        'rankup': [('100', bad), ('101', '301')],
    }
    await at_version_10(path, rows)

    await open_and_close(UserDbConn(str(path)))

    assert contents(path)['user_handle'] == [(12, 100, 'petr', 1)]
    assert contents(path)['rankup'] == [(101, 301)]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == 'tle.util.db.user_migrations'
        and record.levelname == 'WARNING'
    ]
    assert (
        f'Migration 11 left out row 2 of user_handle: user_id {bad!r},' in (warnings[0])
    )
    assert (
        f'Migration 11 left out row 1 of rankup: channel_id {bad!r},' in (warnings[2])
    )
    assert len(warnings) == 4  # and how many rows each kept


async def test_the_members_of_a_rated_vc_left_out_go_with_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / 'user.db'
    rows = {
        'rated_vcs': [
            (1, 1, 0.0, 1.0, 1, 'g', None, None, None, None),
            (2, 1, 0.0, 1.0, 1, '100', None, None, None, None),
        ],
        # A member of a vc that was never stored stays, as before.
        'rated_vc_users': [
            (1, '11', 1500, None),
            (2, '11', 1510, None),
            (9, '12', 1, None),
        ],
    }
    await at_version_10(path, rows)

    await open_and_close(UserDbConn(str(path)))

    assert contents(path)['rated_vc_users'] == [
        (2, 11, 1510, None),
        (9, 12, 1, None),
    ]
    assert 'left out row 1 of rated_vc_users: its rated vc 1 was left out' in (
        caplog.text
    )


async def test_access_settings_without_a_server_stop_only_migration_11(
    tmp_path: Path,
) -> None:
    # Those before it are done, each in its own transaction; the copy from
    # before the upgrade has the file as it was.
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO access_settings VALUES ('guild', '{}')")
        conn.commit()
    original = (schema(path), contents(path))

    with pytest.raises(MigrationError, match='Row 2 of access_settings'):
        await open_and_close(UserDbConn(str(path)))

    assert version_of(path) == 10
    with closing(sqlite3.connect(path)) as conn:
        kinds = conn.execute('SELECT typeof(guild_id) FROM access_settings').fetchall()
    assert kinds == [('text',), ('text',)]
    backup = tmp_path / 'user.db.v0.bak'
    assert (schema(backup), contents(backup)) == original


@pytest.mark.parametrize('bad', ['not-a-guild', None, '0100'])
async def test_access_settings_without_a_server_stop_the_upgrade(
    tmp_path: Path, bad: Any
) -> None:
    # Leaving them out would drop that server's limits without a word.
    path = tmp_path / 'user.db'
    await at_version_10(path, {'access_settings': [('100', '{}'), (bad, '{"v": 1}')]})
    original = (schema(path), contents(path))

    conn = UserDbConn(str(path))
    with pytest.raises(MigrationError) as refused:
        await conn.connect()

    assert str(refused.value) == (
        f'Migration 11 (store discord ids as integers) of {path} failed: Row 2 of'
        f' access_settings has guild_id {bad!r}, which is not a Discord ID, so its'
        ' server is unknown. Fix that row or delete it, then start the bot again:'
        ' this migration changed nothing.'
    )
    assert conn._db is None
    assert version_of(path) == 10
    assert (schema(path), contents(path)) == original
    backup = tmp_path / 'user.db.v10.bak'
    assert (schema(backup), contents(backup)) == original


async def test_migration_11_can_run_again(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    await at_version_10(path)
    await open_and_close(UserDbConn(str(path)))
    done = (schema(path), contents(path), triggers_indexes_and_sequences(path))

    db = await bare(path)
    try:
        assert user_migrations.MIGRATIONS[10].version == 11
        async with db.transaction():
            await user_migrations.MIGRATIONS[10].apply(db)
    finally:
        await db.close()

    assert (schema(path), contents(path), triggers_indexes_and_sequences(path)) == done


async def test_rated_vcs_finished_before_are_never_posted(tmp_path: Path) -> None:
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_VERSIONS, path)
    db = await bare(path)
    try:
        await migrate(db, user_migrations.MIGRATIONS[:4])
        for status in (1, 0):  # finished, ongoing
            await db.execute(
                'INSERT INTO rated_vcs (contest_id, start_time, finish_time, status,'
                ' guild_id) VALUES (1, 0, 1, ?, ?)',
                (status, GUILD),
            )
    finally:
        await db.close()

    await open_and_close(UserDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            'SELECT status, results_post, standings_message_id, results_channel_id,'
            ' results_parts FROM rated_vcs ORDER BY id'
        ).fetchall()
    # Done for the finished one; nothing yet for the one that runs.
    assert rows == [(1, 2, None, None, None), (0, None, None, None, None)]


async def test_a_cache_db_loses_the_duplicate_indexes(tmp_path: Path) -> None:
    path = tmp_path / 'cache.db'
    load(CACHE_DB_BEFORE_VERSIONS, path)

    await open_and_close(CacheDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        indexes = {
            name
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND name NOT LIKE 'sqlite_autoindex_%'"
            )
        }
    assert indexes == {'ix_rating_change_handle_time_rating'}


async def test_a_cache_db_keys_its_problems_by_contest_and_index(
    tmp_path: Path,
) -> None:
    # Once by name: of problems with one name in different contests, one.
    path = tmp_path / 'cache.db'
    load(CACHE_DB_BEFORE_VERSIONS, path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            'INSERT INTO problem VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            [
                (1, None, 'A', 'Game', 'PROGRAMMING', None, 1500, '[]'),
                (2, None, 'C', 'Array', 'PROGRAMMING', None, 1800, '["dp"]'),
                # Never kept by the cache: it is of no contest.
                (None, 'acmsguru', '100', 'A+B', 'PROGRAMMING', None, None, '[]'),
            ],
        )
        conn.commit()

    await open_and_close(CacheDbConn(str(path)))

    with closing(sqlite3.connect(path)) as conn:
        columns = conn.execute('PRAGMA table_info(problem)').fetchall()
        key = [name for _, name, *_, pk in sorted(columns, key=lambda c: c[-1]) if pk]
        rows = conn.execute(
            'SELECT contest_id, [index], name, rating, tags FROM problem'
            ' ORDER BY contest_id'
        ).fetchall()
        conn.execute(
            "INSERT INTO problem (contest_id, [index], name) VALUES (2, 'B', 'Game')"
        )
    assert key == ['contest_id', 'index']
    assert rows == [(1, 'A', 'Game', 1500, '[]'), (2, 'C', 'Array', 1800, '["dp"]')]


async def _break(db: Database) -> None:
    await db.execute('DROP TABLE IF EXISTS starboard')
    raise RuntimeError('boom')


async def test_an_upgrade_that_fails_stops_at_the_last_version_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each migration is all or nothing: the file keeps the ones done, and the
    # copy from before the upgrade.
    path = tmp_path / 'user.db'
    load(USER_DB_BEFORE_V1_STARBOARDS, path)
    original = (schema(path), contents(path))
    broken = Migration(2, 'broken', _break)
    monkeypatch.setattr(
        user_migrations, 'MIGRATIONS', (user_migrations.MIGRATIONS[0], broken)
    )

    conn = UserDbConn(str(path))
    with pytest.raises(MigrationError) as refused:
        await conn.connect()

    assert str(refused.value) == f'Migration 2 (broken) of {path} failed: boom'
    assert conn._db is None  # nothing left open
    assert version_of(path) == 1
    assert OLD_TABLES <= set(schema(path))  # migration 2 left no trace
    backup = tmp_path / 'user.db.v0.bak'
    assert (schema(backup), contents(backup)) == original


# A newer file stops the bot


@pytest.mark.parametrize(
    ('make_conn', 'name', 'latest'),
    [(UserDbConn, 'user.db', USER_LATEST), (CacheDbConn, 'cache.db', CACHE_LATEST)],
    ids=['user.db', 'cache.db'],
)
async def test_a_file_newer_than_the_code_is_refused(
    tmp_path: Path, make_conn: Any, name: str, latest: int
) -> None:
    path = tmp_path / name
    await open_and_close(make_conn(str(path)))
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            'INSERT INTO schema_version (version, name, applied_at) VALUES (?, ?, 0)',
            (latest + 1, 'from a newer bot'),
        )
        conn.commit()
    before = (schema(path), contents(path))

    refused_conn = make_conn(str(path))
    with pytest.raises(MigrationError) as refused:
        await refused_conn.connect()

    # It names the file and both versions.
    assert str(refused.value) == (
        f'The database {path} has schema version {latest + 1}, newer than this '
        f'code (version {latest}); refusing to start.'
    )
    assert (schema(path), contents(path)) == before
    assert refused_conn._db is None  # nothing left open
    assert list(tmp_path.glob('*.bak')) == []


async def test_a_refused_cache_db_closes_the_user_db_opened_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The bot doesn't hold user.db yet, so its close() can't reach it; left
    # open, its connection's thread would keep the process alive.
    user_path, cache_path = tmp_path / 'user.db', tmp_path / 'cache.db'
    await open_and_close(CacheDbConn(str(cache_path)))
    with closing(sqlite3.connect(cache_path)) as conn:
        conn.execute(
            "INSERT INTO schema_version (version, name, applied_at) VALUES (9, 'x', 0)"
        )
        conn.commit()
    monkeypatch.setattr(constants, 'USER_DB_FILE_PATH', user_path)
    monkeypatch.setattr(constants, 'CACHE_DB_FILE_PATH', cache_path)
    monkeypatch.setattr(cf, 'initialize', AsyncMock())
    monkeypatch.setattr(cf_common, 'user_db', None)

    with pytest.raises(MigrationError, match='newer than this code'):
        await cf_common.initialize(object(), nodb=False)

    user_db = cf_common.user_db
    closed = user_db.database.closed
    await user_db.close()  # if it isn't, so that the test fails, not hangs
    assert closed


async def test_caches_that_fail_to_load_close_both_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Such as a cache.db too damaged to read: the bot holds neither database
    # yet, so its close() can't reach them.
    from tle.util.cache.cache_system import CacheSystem

    user_path, cache_path = tmp_path / 'user.db', tmp_path / 'cache.db'
    monkeypatch.setattr(constants, 'USER_DB_FILE_PATH', user_path)
    monkeypatch.setattr(constants, 'CACHE_DB_FILE_PATH', cache_path)
    monkeypatch.setattr(cf, 'initialize', AsyncMock())
    monkeypatch.setattr(cf_common, 'user_db', None)
    monkeypatch.setattr(cf_common, 'cf_cache', None)
    monkeypatch.setattr(
        CacheSystem, 'run', AsyncMock(side_effect=sqlite3.DatabaseError('malformed'))
    )

    with pytest.raises(sqlite3.DatabaseError):
        await cf_common.initialize(object(), nodb=False)

    user_db, cache = cf_common.user_db, cf_common.cf_cache
    closed = (user_db.database.closed, cache.conn.database.closed)
    # If they aren't, so that the test fails, not hangs.
    await user_db.close()
    await cache.conn.close()
    assert closed == (True, True)
