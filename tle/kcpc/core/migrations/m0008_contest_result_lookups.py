"""Migration 8: find a handle's contest result entries by an index.

Reading an AtCoder profile looks up the watched contests that have the
handle's entry. The primary key starts with the platform, then the contest,
so that read every entry of the platform; this index starts with the platform,
then the handle. The handle keeps its case-insensitive collation.
"""

from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations.base import Migration


async def apply(db: Database) -> None:
    await db.execute(
        'CREATE INDEX ix_contest_result_entry_handle'
        ' ON contest_result_entry (platform, handle)'
    )


MIGRATION = Migration(8, 'contest_result_lookups', apply)
