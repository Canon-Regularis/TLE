"""Put a copy of a database back: ``python -m tle.restore COPY``.

Run it with the bot stopped, as the bot's user. COPY is a daily copy,
``data/db/backups/<name>.<time>.bak``, or one made before an upgrade,
``data/db/<name>.v<N>.bak``; its name says which database it replaces. What
changed since the copy was made is lost. The database it replaces is kept
beside it, with its -wal and -shm files (see ``tle.kcpc.core.backups.restore``).
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from tle.kcpc.core.backups import database_for, restore
from tle.kcpc.core.errors import BackupError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m tle.restore',
        description='Put a copy of a database back. Stop the bot first.',
    )
    parser.add_argument('copy', type=Path, help='the copy to restore')
    args = parser.parse_args(argv)
    try:
        database = database_for(args.copy)
        restored = restore(args.copy, database, now=datetime.now(timezone.utc))
    except (BackupError, OSError) as exc:
        print(f'Not restored: {exc}', file=sys.stderr)
        return 1
    print(
        f'Restored {restored.database} from {restored.copy} '
        f'(schema version {restored.version}).'
    )
    for kept in restored.kept:
        print(f'Kept what it replaced as {kept}.')
    print('Start the bot.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
