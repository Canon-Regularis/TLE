"""Time the database lookups and loops of issue #21, before and after it.

    python -m extra.benchmark_db [--scale 1] [--repeat 15] [--dir PATH] [--keep]

It builds a large user.db, cache.db and kcpc.db with the migrations released
before #21, fills them with made-up rows, copies them, and opens the copies
with every migration, as an upgrade would. Then it times each case on both,
through the bot's own classes (UserDbConn, CacheDbConn, ResultRepo), so that
the cost of each call to the database thread counts. A loop is timed as the
code ran it before (one call per item) and as it runs now (one call).

It prints Markdown for the pull request: the time of each case before and
after (the median and the 95th percentile of its runs), how long each
migration took, and how SQLite planned the lookups before and after. The
files are made in a temporary folder, deleted at the end unless ``--keep``.
"""

import argparse
import asyncio
import random
import shutil
import sqlite3
import statistics
import tempfile
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations import ALL_MIGRATIONS, Migration, open_database
from tle.kcpc.features.contests.results_repo import (
    ResultContest,
    ResultOutcome,
    ResultRepo,
)
from tle.util import codeforces_api as cf
from tle.util.db import cache_migrations, user_migrations
from tle.util.db.cache_db_conn import CacheDbConn
from tle.util.db.user_db_conn import DuelType, UserDbConn, namedtuple_factory

# The migrations released before #21.
USER_BEFORE = user_migrations.MIGRATIONS[:2]
CACHE_BEFORE = cache_migrations.MIGRATIONS[:1]
KCPC_BEFORE = ALL_MIGRATIONS[:7]

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
# The server whose members the loops read, and a smaller one.
BIG_GUILD = '1'
SMALL_GUILD = '2'
DUEL_COMPLETE = 5


@dataclass(frozen=True)
class Sizes:
    handles: int
    small_guild: int
    cf_users: int
    duelists: int
    duels: int
    challenges: int
    reposts: int
    vcs: int
    vc_members: int
    contests: int
    rating_changes: int
    result_entries: int

    @classmethod
    def at(cls, scale: float) -> 'Sizes':
        def n(count: int) -> int:
            return max(10, int(count * scale))

        return cls(
            handles=n(60_000),
            small_guild=n(1_000),
            cf_users=n(100_000),
            duelists=n(2_000),
            duels=n(300_000),
            challenges=n(500_000),
            reposts=n(300_000),
            vcs=n(20_000),
            vc_members=n(150_000),
            contests=n(2_000),
            rating_changes=n(3_000_000),
            result_entries=n(400_000),
        )


@dataclass
class Connections:
    user: UserDbConn
    cache: CacheDbConn
    results: ResultRepo
    kcpc: Database

    async def close(self) -> None:
        await self.user.close()
        await self.cache.close()
        await self.kcpc.close()


# Making the files


def cf_user(n: int) -> cf.User:
    """The cached Codeforces account of user ``n``."""
    return cf.User(
        f'user{n}', None, None, None, None, None, 0, 1500, 1600, 0, 0, 0, _PHOTO
    )


_PHOTO = 'https://userpic.codeforces.org/no-title.jpg'


async def make_files(folder: Path, sizes: Sizes, rng: random.Random) -> None:
    """The three files at the schema released before #21, full of rows."""
    for path, migrations, options in (
        (folder / 'user.db', USER_BEFORE, _USER_OPTIONS),
        (folder / 'cache.db', CACHE_BEFORE, _CACHE_OPTIONS),
        (folder / 'kcpc.db', KCPC_BEFORE, {}),
    ):
        db = await open_database(path, migrations, backup=False, **options)
        await db.close()
    with closing(sqlite3.connect(folder / 'user.db')) as conn:
        _fill_user_db(conn, sizes, rng)
    with closing(sqlite3.connect(folder / 'cache.db')) as conn:
        _fill_cache_db(conn, sizes, rng)
    with closing(sqlite3.connect(folder / 'kcpc.db')) as conn:
        _fill_kcpc_db(conn, sizes, rng)


def _fill_user_db(conn: sqlite3.Connection, sizes: Sizes, rng: random.Random) -> None:
    handles = [
        (
            str(n),
            BIG_GUILD if n < sizes.handles // 2 else str(3 + n % 100),
            f'user{n}',
            1,
        )
        for n in range(sizes.handles)
    ]
    handles += [(str(n), SMALL_GUILD, f'user{n}', 1) for n in range(sizes.small_guild)]
    conn.executemany('INSERT INTO user_handle VALUES (?, ?, ?, ?)', handles)
    conn.executemany(
        'INSERT INTO cf_user_cache VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [cf_user(n) for n in range(sizes.cf_users)],
    )
    conn.executemany(
        'INSERT INTO duelist (user_id, rating) VALUES (?, ?)',
        [(n, rng.randint(1000, 2500)) for n in range(sizes.duelists)],
    )
    duels = []
    for n in range(sizes.duels):
        challenger, challengee = rng.sample(range(sizes.duelists), 2)
        start = 1_600_000_000 + n
        duels.append(
            (
                challenger,
                challengee,
                start,
                start,
                start + 600,
                'A',
                1,
                'A',
                DUEL_COMPLETE,
                1,
                DuelType.OFFICIAL,
            )
        )
    conn.executemany(
        'INSERT INTO duel (challenger, challengee, issue_time, start_time,'
        ' finish_time, problem_name, contest_id, p_index, status, winner, type)'
        ' VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        duels,
    )
    conn.executemany(
        'INSERT INTO challenge (user_id, issue_time, finish_time, problem_name,'
        ' contest_id, p_index, rating_delta, status) VALUES (?, ?, ?, ?, 1, ?, 0, 0)',
        [
            (str(rng.randrange(sizes.duelists)), n, n + 60, f'P{n}', 'A')
            for n in range(sizes.challenges)
        ],
    )
    conn.executemany(
        'INSERT INTO starboard_message_v1 (original_msg_id, starboard_msg_id,'
        ' guild_id, emoji) VALUES (?, ?, ?, ?)',
        [(str(n), str(10**9 + n), BIG_GUILD, 'star') for n in range(sizes.reposts)],
    )
    conn.executemany(
        'INSERT INTO rated_vcs (id, contest_id, start_time, finish_time, status,'
        ' guild_id) VALUES (?, 1, 0, 1, 1, ?)',
        [(n + 1, BIG_GUILD) for n in range(sizes.vcs)],
    )
    members: set[tuple[int, str]] = set()
    while len(members) < sizes.vc_members:
        members.add((rng.randrange(sizes.vcs) + 1, str(rng.randrange(sizes.handles))))
    conn.executemany(
        'INSERT INTO rated_vc_users (vc_id, user_id, rating) VALUES (?, ?, ?)',
        [(vc_id, user_id, rng.randint(1000, 2500)) for vc_id, user_id in members],
    )
    conn.commit()


def _fill_cache_db(conn: sqlite3.Connection, sizes: Sizes, rng: random.Random) -> None:
    conn.executemany(
        'INSERT INTO contest (id, name, start_time, duration, type, phase)'
        " VALUES (?, ?, ?, 7200, 'CF', 'FINISHED')",
        [
            (n, f'Round {n}', 1_500_000_000 + n * 86_400)
            for n in range(1, sizes.contests + 1)
        ],
    )
    conn.executemany(
        'INSERT INTO problem2 (contest_id, [index], name, type, rating, tags)'
        " VALUES (?, ?, ?, 'PROGRAMMING', 1500, '[]')",
        [
            (contest_id, index, f'{contest_id}{index}')
            for contest_id in range(1, sizes.contests + 1)
            for index in 'ABCDEFG'
        ],
    )
    per_contest = max(1, sizes.rating_changes // sizes.contests)
    rows = (
        (
            contest_id,
            f'user{rng.randrange(sizes.cf_users)}',
            rank,
            1_500_000_000 + contest_id * 86_400,
            1500,
            1500 + rng.randint(-100, 100),
        )
        for contest_id in range(1, sizes.contests + 1)
        for rank in range(per_contest)
    )
    conn.executemany(
        'INSERT OR IGNORE INTO rating_change (contest_id, handle, rank,'
        ' rating_update_time, old_rating, new_rating) VALUES (?, ?, ?, ?, ?, ?)',
        rows,
    )
    conn.commit()


def _fill_kcpc_db(conn: sqlite3.Connection, sizes: Sizes, rng: random.Random) -> None:
    contests = sizes.contests
    conn.executemany(
        'INSERT INTO contest_result (platform, external_id, name, end_time,'
        ' status, next_check, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0)',
        [
            (
                'atcoder',
                f'abc{n}',
                f'ABC {n}',
                n,
                'watching' if n % 20 == 0 else 'done',
                n if n % 20 == 0 else None,
            )
            for n in range(contests)
        ],
    )
    per_contest = max(1, sizes.result_entries // contests)
    conn.executemany(
        'INSERT OR IGNORE INTO contest_result_entry (platform, external_id, handle,'
        " old_matches, noted_at) VALUES ('atcoder', ?, ?, ?, 0)",
        (
            (f'abc{n}', f'coder{rng.randrange(sizes.handles)}', rng.randrange(50))
            for n in range(contests)
            for _ in range(per_contest)
        ),
    )
    conn.commit()


# Opening them


_USER_OPTIONS: dict[str, Any] = {
    'name': 'TLE user database',
    'synchronous': 'NORMAL',
    'foreign_keys': False,
    'row_factory': namedtuple_factory,
}
_CACHE_OPTIONS: dict[str, Any] = {
    'name': 'TLE cache database',
    'synchronous': 'NORMAL',
    'foreign_keys': False,
    'row_factory': None,
}


async def connect(
    folder: Path,
    user: Sequence[Migration],
    cache: Sequence[Migration],
    kcpc: Sequence[Migration],
) -> Connections:
    """The bot's classes on the files, with these migrations: what a bot
    released with them would run. They are set on the classes' databases
    directly, as their connect() always runs every migration.
    """
    user_db = UserDbConn(str(folder / 'user.db'))
    user_db._db = await open_database(
        user_db.db_file, user, backup=False, **_USER_OPTIONS
    )
    cache_db = CacheDbConn(str(folder / 'cache.db'))
    cache_db._db = await open_database(
        cache_db.db_file, cache, backup=False, **_CACHE_OPTIONS
    )
    kcpc_db = await open_database(folder / 'kcpc.db', kcpc, backup=False)
    return Connections(user_db, cache_db, ResultRepo(kcpc_db), kcpc_db)


async def migrate(folder: Path) -> list[tuple[str, float]]:
    """Open the copies with every migration, timing each file's upgrade."""
    timings = []
    for name, open_with in (
        ('user.db', lambda: UserDbConn(str(folder / 'user.db'))),
        ('cache.db', lambda: CacheDbConn(str(folder / 'cache.db'))),
    ):
        conn = open_with()
        started = time.perf_counter()
        await conn.connect()
        timings.append((name, time.perf_counter() - started))
        await conn.close()
    started = time.perf_counter()
    db = await open_database(folder / 'kcpc.db', backup=False)
    timings.append(('kcpc.db', time.perf_counter() - started))
    await db.close()
    return timings


# The cases


class _Rollback(Exception):
    """Undoes a write, so that every run finds the same files."""


async def rolled_back(db: Database, write: Callable[[], Awaitable[object]]) -> None:
    try:
        async with db.transaction():
            await write()
            raise _Rollback
    except _Rollback:
        pass


Step = Callable[[Connections], Awaitable[object]]


@dataclass(frozen=True)
class Case:
    name: str
    before: Step
    after: Step
    loop: bool = False  # many calls before: run it fewer times


def cases(sizes: Sizes) -> list[Case]:
    member = 7
    vc_member = 7
    many_users = min(5_000, sizes.cf_users)
    contests = range(1, sizes.contests + 1)
    some_contests = list(contests)[:300]
    done = [
        ResultContest('atcoder', f'abc{n}', f'ABC {n}', None, NOW)
        for n in range(min(500, sizes.contests))
    ]

    # Each the same as stored, so caching them changes nothing between runs.
    users = [cf_user(n) for n in range(many_users)]

    def same(step: Step, name: str) -> Case:
        return Case(name, step, step)

    async def challenge_before(c: Connections) -> None:
        async def write() -> None:
            # What create_duel ran before #21: a check of each member, then the
            # duel, in a schema without the columns added since.
            for user_id in (member, member + 1):
                await c.user.duels.check_duel_challenge(user_id)
            await c.user.database.execute(_OLD_DUEL_INSERT, (member, member + 1))

        await rolled_back(c.user.database, write)

    async def challenge_after(c: Connections) -> None:
        await rolled_back(
            c.user.database,
            lambda: c.user.duels.create_duel(
                member,
                member + 1,
                0.0,
                _PROBLEM,
                1,
                guild_id=1,
                challenger_handle='a',
                challengee_handle='b',
            ),
        )

    async def cache_one_by_one(c: Connections) -> None:
        for user in users:
            await c.user.handles.cache_cf_user(user)

    async def vcratings_before(c: Connections) -> None:
        for user_id, _ in await c.user.handles.get_handles_for_guild(int(SMALL_GUILD)):
            await c.user.rated_vcs.get_vc_rating(user_id, default_if_not_exist=False)

    async def ranklist_before(c: Connections) -> None:
        for user_id, _ in await c.user.duels.get_duelists():
            if await c.user.duels.get_num_duel_completed(user_id) > 0:
                await c.user.handles.get_handle(user_id, int(BIG_GUILD))

    async def problemsets_before(c: Connections) -> None:
        for contest_id in some_contests:
            await c.cache.fetch_problemset(contest_id)

    async def counts_before(c: Connections) -> None:
        for contest_id in contests:
            await c.cache.fetch_problemset(contest_id)

    async def saved_before(c: Connections) -> None:
        for contest_id in contests:
            await c.cache.has_rating_changes_saved(contest_id)

    async def add_done_before(c: Connections) -> None:
        # Stored already, so nothing changes between runs. One statement per
        # contest, in one transaction, as add_done ran them.
        async with c.kcpc.transaction():
            for contest in done:
                await c.results.add_done([contest], ResultOutcome.MISSED, now=NOW)

    async def remove_handle_before(c: Connections) -> None:
        # The statement remove_handle ran, before the index it now uses.
        await c.user.database.execute(
            'DELETE FROM user_handle WHERE UPPER(handle) = UPPER(?) AND guild_id = ?',
            ('nobody', int(BIG_GUILD)),
        )

    return [
        same(lambda c: c.user.handles.fetch_cf_user('USER777'), 'fetch_cf_user'),
        same(
            lambda c: c.user.handles.get_user_id('USER5', int(BIG_GUILD)), 'get_user_id'
        ),
        Case(
            'remove_handle',
            remove_handle_before,
            lambda c: c.user.handles.remove_handle('nobody', int(BIG_GUILD)),
        ),
        same(
            lambda c: c.user.duels.check_duel_challenge(member), 'check_duel_challenge'
        ),
        same(lambda c: c.user.duels.get_duels(member), 'get_duels'),
        same(
            lambda c: c.user.duels.get_num_duel_completed(member),
            'get_num_duel_completed',
        ),
        same(lambda c: c.user.gitgud.gitlog(member), 'gitlog'),
        same(
            lambda c: c.user.starboard.get_starboard_original(1),
            'get_starboard_original',
        ),
        same(
            lambda c: c.user.starboard.remove_starboard_message(starboard_msg_id=1),
            'remove_starboard_message',
        ),
        same(
            lambda c: c.user.rated_vcs.get_ongoing_rated_vc_ids(),
            'get_ongoing_rated_vc_ids',
        ),
        same(lambda c: c.user.rated_vcs.get_vc_rating(vc_member), 'get_vc_rating'),
        same(
            lambda c: c.user.rated_vcs.leave_ongoing_rated_vc(0, int(BIG_GUILD)),
            'leave_ongoing_rated_vc',
        ),
        same(
            lambda c: c.results.claimants('atcoder', 'coder7', 99, now=NOW),
            'claimants (kcpc.db)',
        ),
        Case('create a duel', challenge_before, challenge_after),
        Case(
            f'cache {many_users} accounts',
            cache_one_by_one,
            lambda c: c.user.handles.cache_cf_users(users),
            loop=True,
        ),
        Case(
            f';vcratings ({sizes.small_guild} members)',
            vcratings_before,
            lambda c: c.user.rated_vcs.get_vc_ratings_for_guild(int(SMALL_GUILD)),
            loop=True,
        ),
        Case(
            f';duel ranklist ({sizes.duelists} duelists)',
            ranklist_before,
            lambda c: c.user.duels.get_ranked_duelists(int(BIG_GUILD)),
            loop=True,
        ),
        Case(
            f';fullsolve counts ({sizes.contests} contests)',
            counts_before,
            lambda c: c.cache.fetch_problem_counts(),
            loop=True,
        ),
        Case(
            f';plot extreme ({len(some_contests)} contests)',
            problemsets_before,
            lambda c: c.cache.fetch_problemsets(some_contests),
            loop=True,
        ),
        Case(
            f'contests with rating changes ({sizes.contests})',
            saved_before,
            lambda c: c.cache.contests_with_rating_changes(contests),
            loop=True,
        ),
        Case(
            f'add_done of {len(done)} contests (kcpc.db)',
            add_done_before,
            lambda c: c.results.add_done(done, ResultOutcome.MISSED, now=NOW),
            loop=True,
        ),
        same(
            lambda c: c.cache.get_rating_changes_for_handle('user7'),
            'get_rating_changes_for_handle',
        ),
        same(
            lambda c: c.cache.get_latest_rating_by_handle(),
            'get_latest_rating_by_handle',
        ),
    ]


_OLD_DUEL_INSERT = (
    'INSERT INTO duel (challenger, challengee, issue_time, problem_name,'
    " contest_id, p_index, status, type) VALUES (?, ?, 0, 'A', 1, 'A', 0, 1)"
)


@dataclass(frozen=True)
class _Problem:
    name: str = 'A'
    contestId: int = 1
    index: str = 'A'


_PROBLEM = _Problem()


# Timing and plans


async def timed(step: Step, conns: Connections, runs: int) -> list[float]:
    times = []
    for _ in range(runs):
        started = time.perf_counter()
        await step(conns)
        times.append(time.perf_counter() - started)
    return times


def describe(times: list[float]) -> str:
    median = statistics.median(times) * 1000
    p95 = sorted(times)[max(0, round(0.95 * len(times)) - 1)] * 1000
    return f'{median:.2f} / {p95:.2f}'


def compare(before: list[float], after: list[float]) -> str:
    """How many times faster the medians are after, or slower."""
    ratio = statistics.median(before) / max(statistics.median(after), 1e-9)
    if ratio >= 1:
        return f'{ratio:.1f}x'
    return f'{1 / ratio:.1f}x slower'


async def plans(step: Step, conns: Connections) -> list[str]:
    """How SQLite plans the statements of one run of ``step``."""
    recorded: list[tuple[Database, str, Any]] = []
    databases = [conns.user.database, conns.cache.database, conns.kcpc]
    for database in databases:
        for name in ('execute', 'fetchone', 'fetchall'):
            method = getattr(Database, name)

            def record(
                sql: str, params: Any = (), *, _db=database, _method=method
            ) -> Any:
                recorded.append((_db, sql, params))
                return _method(_db, sql, params)

            setattr(database, name, record)
    try:
        await step(conns)
    finally:
        for database in databases:
            for name in ('execute', 'fetchone', 'fetchall'):
                database.__dict__.pop(name, None)
    steps = []
    for database, sql, params in recorded:
        if sql.lstrip().upper().startswith(('BEGIN', 'COMMIT', 'ROLLBACK')):
            continue
        rows = await database.fetchall(f'EXPLAIN QUERY PLAN {sql}', params)
        steps.extend(row[3] for row in rows)
    return steps


async def run(folder: Path, scale: float, repeat: int) -> str:
    """Build the files in ``folder``, time every case, and say how it went."""
    sizes = Sizes.at(scale)
    rng = random.Random(21)
    before_dir, after_dir = folder / 'before', folder / 'after'
    before_dir.mkdir(parents=True)
    await make_files(before_dir, sizes, rng)
    shutil.copytree(before_dir, after_dir)
    migrations = await migrate(after_dir)
    before = await connect(before_dir, USER_BEFORE, CACHE_BEFORE, KCPC_BEFORE)
    after = await connect(
        after_dir,
        user_migrations.MIGRATIONS,
        cache_migrations.MIGRATIONS,
        ALL_MIGRATIONS,
    )
    lines = [
        f'Sizes: {sizes}',
        '',
        '| Case | Before, ms (median / p95) | After, ms (median / p95) | Faster |',
        '| --- | --- | --- | --- |',
    ]
    plan_lines = [
        '',
        '### Plans, before -> after',
        '',
        "Statements that triggers run aren't listed: those of 'create a duel' look",
        'up its members by the duel indexes.',
        '',
    ]
    try:
        for case in cases(sizes):
            runs = max(1, repeat // 5) if case.loop else repeat
            await case.before(before)  # warm up
            await case.after(after)
            before_times: list[float] = []
            after_times: list[float] = []
            for _ in range(runs):  # alternated, so that neither gets a warmer machine
                before_times += await timed(case.before, before, 1)
                after_times += await timed(case.after, after, 1)
            lines.append(
                f'| {case.name} | {describe(before_times)} | {describe(after_times)}'
                f' | {compare(before_times, after_times)} |'
            )
            if not case.loop:
                plan_lines.append(f'- **{case.name}**')
                plan_lines.append(
                    f'  - before: {"; ".join(await plans(case.before, before))}'
                )
                plan_lines.append(
                    f'  - after: {"; ".join(await plans(case.after, after))}'
                )
    finally:
        await before.close()
        await after.close()
    lines += [
        '',
        '| Upgrade | Seconds | Size before, MB | Size after, MB |',
        '| --- | --- | --- | --- |',
    ]
    for name, seconds in migrations:
        size_before = (before_dir / name).stat().st_size / 1e6
        size_after = (after_dir / name).stat().st_size / 1e6
        lines.append(
            f'| {name} | {seconds:.2f} | {size_before:.1f} | {size_after:.1f} |'
        )
    return '\n'.join(lines + plan_lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog='python -m extra.benchmark_db', description=__doc__
    )
    parser.add_argument('--scale', type=float, default=1.0, help='of the default sizes')
    parser.add_argument('--repeat', type=int, default=15, help='runs of each lookup')
    parser.add_argument('--dir', type=Path, help='where to make the files')
    parser.add_argument('--keep', action='store_true', help='keep the files')
    args = parser.parse_args()
    folder = Path(tempfile.mkdtemp(dir=args.dir))
    try:
        print(asyncio.run(run(folder, args.scale, args.repeat)))
    finally:
        if args.keep:
            print(f'\nThe files are in {folder}')
        else:
            shutil.rmtree(folder)


if __name__ == '__main__':
    main()
