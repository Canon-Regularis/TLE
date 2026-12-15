"""The schema of cache.db, one numbered migration at a time.

Run by ``tle.kcpc.core.migrations``: each migration in one transaction, with
the version it brings the file to. Never edit a released migration: change the
schema by adding a new one.
"""

from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations.base import Migration


async def _adopt_the_schema(db: Database) -> None:
    """The schema as it was before versions: what a file without a version
    has already, so every statement keeps what is there.
    """
    # Table for contests from the contest.list endpoint.
    await db.execute(
        'CREATE TABLE IF NOT EXISTS contest ('
        'id             INTEGER NOT NULL,'
        'name           TEXT,'
        'start_time     INTEGER,'
        'duration       INTEGER,'
        'type           TEXT,'
        'phase          TEXT,'
        'prepared_by    TEXT,'
        'PRIMARY KEY (id)'
        ')'
    )

    # Table for problems from the problemset.problems endpoint.
    await db.execute(
        'CREATE TABLE IF NOT EXISTS problem ('
        'contest_id       INTEGER,'
        'problemset_name  TEXT,'
        '[index]          TEXT,'
        'name             TEXT NOT NULL,'
        'type             TEXT,'
        'points           REAL,'
        'rating           INTEGER,'
        'tags             TEXT,'
        'PRIMARY KEY (name)'
        ')'
    )

    # Table for rating changes fetched from contest.ratingChanges
    # endpoint for every contest.
    await db.execute(
        'CREATE TABLE IF NOT EXISTS rating_change ('
        'contest_id           INTEGER NOT NULL,'
        'handle               TEXT NOT NULL,'
        'rank                 INTEGER,'
        'rating_update_time   INTEGER,'
        'old_rating           INTEGER,'
        'new_rating           INTEGER,'
        'UNIQUE (contest_id, handle)'
        ')'
    )
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_rating_change_contest_id
        ON rating_change (contest_id)
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_rating_change_handle
        ON rating_change (handle)
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_rating_change_handle_time_rating
        ON rating_change (handle, rating_update_time, new_rating)
    """)

    # Table for problems fetched from contest.standings endpoint for
    # every contest. This is separate from table problem as it contains
    # the same problem twice if it appeared in both Div 1 and Div 2 of
    # some round.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS problem2 (
            contest_id       INTEGER,
            problemset_name  TEXT,
            [index]          TEXT,
            name             TEXT NOT NULL,
            type             TEXT,
            points           REAL,
            rating           INTEGER,
            tags             TEXT,
            PRIMARY KEY (contest_id, [index])
        )
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_problem2_contest_id
        ON problem2 (contest_id)
    """)


async def _drop_the_duplicate_indexes(db: Database) -> None:
    """Each repeats the start of another index, which serves its lookups, and
    each insert into a large table had to update it too.
    """
    # The start of UNIQUE (contest_id, handle).
    await db.execute('DROP INDEX IF EXISTS ix_rating_change_contest_id')
    # The start of ix_rating_change_handle_time_rating.
    await db.execute('DROP INDEX IF EXISTS ix_rating_change_handle')
    # The start of the primary key (contest_id, [index]).
    await db.execute('DROP INDEX IF EXISTS ix_problem2_contest_id')


async def _key_problems_by_contest_and_index(db: Database) -> None:
    """One problem per contest and index, rather than per name: problems of
    one name in different contests are different problems. Each problem kept
    so far stays.
    """
    await db.execute("""
        CREATE TABLE problem_by_contest (
            contest_id       INTEGER NOT NULL,
            problemset_name  TEXT,
            [index]          TEXT NOT NULL,
            name             TEXT NOT NULL,
            type             TEXT,
            points           REAL,
            rating           INTEGER,
            tags             TEXT,
            PRIMARY KEY (contest_id, [index])
        )
    """)
    await db.execute("""
        INSERT OR IGNORE INTO problem_by_contest
        SELECT contest_id, problemset_name, [index], name, type, points, rating, tags
        FROM problem
        WHERE contest_id IS NOT NULL AND [index] IS NOT NULL
    """)
    await db.execute('DROP TABLE problem')
    await db.execute('ALTER TABLE problem_by_contest RENAME TO problem')


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, 'adopt the schema', _adopt_the_schema),
    Migration(2, 'drop the duplicate indexes', _drop_the_duplicate_indexes),
    Migration(
        3,
        'key problems by contest and index',
        _key_problems_by_contest_and_index,
    ),
)
