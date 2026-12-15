"""Component tests for tle.util.db.cache_db_conn — async in-memory aiosqlite."""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import pytest

from tests.dbfaults import (
    assert_no_open_transaction,
    fails_cleanly_at_every_statement,
)
from tle.util.codeforces_api import Problem, RatingChange
from tle.util.db.cache_db_conn import CacheDbConn

TABLES = ('contest', 'problem', 'rating_change', 'problem2')


@asynccontextmanager
async def opened(path: Path) -> AsyncIterator[CacheDbConn]:
    db = CacheDbConn(str(path))
    await db.connect()
    try:
        yield db
    finally:
        await db.close()


def committed_rows(path: Path, query: str) -> list[tuple]:
    """What another connection reads: only what is committed."""
    with closing(sqlite3.connect(path)) as other:
        return other.execute(query).fetchall()


class TestTableCreation:
    async def test_tables_exist(self, cache_db):
        rows = await cache_db.database.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
        table_names = {row[0] for row in rows}
        assert set(TABLES).issubset(table_names)


class TestContestCache:
    async def test_cache_and_fetch(self, cache_db):
        contests = [(1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None)]
        await cache_db.cache_contests(contests)
        fetched = await cache_db.fetch_contests()
        assert len(fetched) == 1
        assert fetched[0].id == 1
        assert fetched[0].name == 'Round #1'

    async def test_multiple(self, cache_db):
        contests = [
            (1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None),
            (2, 'Round #2', 2000, 7200, 'CF', 'FINISHED', None),
        ]
        await cache_db.cache_contests(contests)
        fetched = await cache_db.fetch_contests()
        assert len(fetched) == 2

    async def test_upsert(self, cache_db):
        contests = [(1, 'Round #1', 1000, 7200, 'CF', 'BEFORE', None)]
        await cache_db.cache_contests(contests)
        updated = [(1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None)]
        await cache_db.cache_contests(updated)
        fetched = await cache_db.fetch_contests()
        assert len(fetched) == 1
        assert fetched[0].phase == 'FINISHED'


class TestProblemCache:
    def _make_problem(self, **kwargs):
        defaults = dict(
            contestId=1,
            problemsetName=None,
            index='A',
            name='Test Problem',
            type='PROGRAMMING',
            points=None,
            rating=1500,
            tags=['dp', 'math'],
        )
        defaults.update(kwargs)
        return Problem(**defaults)

    async def test_cache_and_fetch(self, cache_db):
        prob = self._make_problem()
        await cache_db.cache_problems([prob])
        fetched = await cache_db.fetch_problems()
        assert len(fetched) == 1
        assert fetched[0].name == 'Test Problem'

    async def test_tag_json_roundtrip(self, cache_db):
        prob = self._make_problem(tags=['dp', 'math', 'greedy'])
        await cache_db.cache_problems([prob])
        fetched = await cache_db.fetch_problems()
        assert fetched[0].tags == ['dp', 'math', 'greedy']

    async def test_empty_tags(self, cache_db):
        prob = self._make_problem(tags=[])
        await cache_db.cache_problems([prob])
        fetched = await cache_db.fetch_problems()
        assert fetched[0].tags == []

    async def test_the_problem_list_replaces_the_one_stored(self, cache_db):
        await cache_db.cache_problems([self._make_problem(rating=1500)])
        await cache_db.cache_problems(
            [self._make_problem(contestId=2, index='B', rating=1700, tags=[])]
        )
        (fetched,) = await cache_db.fetch_problems()
        assert (fetched.contestId, fetched.index, fetched.rating, fetched.tags) == (
            2,
            'B',
            1700,
            [],
        )

    async def test_problems_of_one_name_in_different_contests_are_both_stored(
        self, cache_db
    ):
        await cache_db.cache_problems(
            [self._make_problem(), self._make_problem(contestId=2, index='B')]
        )

        fetched = await cache_db.fetch_problems()

        assert sorted((each.contestId, each.index) for each in fetched) == [
            (1, 'A'),
            (2, 'B'),
        ]


class TestRatingChanges:
    def _make_change(self, **kwargs):
        defaults = dict(
            contestId=1,
            contestName='Round #1',
            handle='tourist',
            rank=1,
            ratingUpdateTimeSeconds=1000,
            oldRating=3000,
            newRating=3050,
        )
        defaults.update(kwargs)
        return RatingChange(**defaults)

    async def test_save_and_fetch_by_contest(self, cache_db):
        # Need to cache the contest first for the JOIN
        contest = [(1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None)]
        await cache_db.cache_contests(contest)
        change = self._make_change()
        await cache_db.save_rating_changes([change])
        fetched = await cache_db.get_rating_changes_for_contest(1)
        assert len(fetched) == 1
        assert fetched[0].handle == 'tourist'

    async def test_has_saved(self, cache_db):
        change = self._make_change()
        await cache_db.save_rating_changes([change])
        assert await cache_db.has_rating_changes_saved(1) is True
        assert await cache_db.has_rating_changes_saved(999) is False

    async def test_contests_with_changes_are_found_in_chunks(self, cache_db):
        # More contests than one query binds.
        saved = set(range(1, 1300, 3))
        await cache_db.save_rating_changes(
            [self._make_change(contestId=contest_id) for contest_id in saved]
        )

        found = await cache_db.contests_with_rating_changes(range(1, 1301))

        assert found == saved
        assert await cache_db.contests_with_rating_changes([]) == set()

    async def test_fetch_by_handle(self, cache_db):
        contest = [(1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None)]
        await cache_db.cache_contests(contest)
        change = self._make_change()
        await cache_db.save_rating_changes([change])
        fetched = await cache_db.get_rating_changes_for_handle('tourist')
        assert len(fetched) == 1

    async def test_get_all(self, cache_db):
        await cache_db.cache_contests(
            [
                (1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None),
                (2, 'Round #2', 2000, 7200, 'CF', 'FINISHED', None),
            ]
        )
        changes = [
            self._make_change(contestId=1, handle='alice'),
            self._make_change(contestId=2, handle='bob'),
        ]
        await cache_db.save_rating_changes(changes)
        all_changes = list(await cache_db.get_all_rating_changes())
        assert len(all_changes) == 2

    async def test_clear_all(self, cache_db):
        change = self._make_change()
        await cache_db.save_rating_changes([change])
        await cache_db.clear_rating_changes()
        assert await cache_db.has_rating_changes_saved(1) is False

    async def test_clear_by_contest(self, cache_db):
        changes = [
            self._make_change(contestId=1, handle='alice'),
            self._make_change(contestId=2, handle='bob'),
        ]
        await cache_db.save_rating_changes(changes)
        await cache_db.clear_rating_changes(contest_id=1)
        assert await cache_db.has_rating_changes_saved(1) is False
        assert await cache_db.has_rating_changes_saved(2) is True

    async def test_a_change_saved_again_is_updated(self, cache_db):
        await cache_db.save_rating_changes([self._make_change(newRating=3050)])
        await cache_db.save_rating_changes(
            [self._make_change(rank=2, ratingUpdateTimeSeconds=2000, newRating=3010)]
        )
        (fetched,) = await cache_db.get_rating_changes_for_handle('tourist')
        assert (fetched.rank, fetched.ratingUpdateTimeSeconds, fetched.newRating) == (
            2,
            2000,
            3010,
        )

    async def test_a_batch_that_fails_stores_none_of_it(self, cache_db):
        changes = [self._make_change(handle='alice'), self._make_change(handle=None)]
        with pytest.raises(sqlite3.IntegrityError):
            await cache_db.save_rating_changes(changes)
        assert await cache_db.has_rating_changes_saved(1) is False
        assert_no_open_transaction(cache_db.database)

    async def test_replacing_changes_replaces_only_those_contests(self, cache_db):
        await cache_db.save_rating_changes(
            [
                self._make_change(contestId=1, handle='alice', newRating=1600),
                self._make_change(contestId=1, handle='carol', newRating=1450),
                self._make_change(contestId=2, handle='bob', newRating=1400),
            ]
        )

        rc = await cache_db.replace_rating_changes(
            [1, 3],
            [
                self._make_change(contestId=1, handle='alice', newRating=1650),
                self._make_change(contestId=3, handle='dave', newRating=1350),
            ],
        )

        assert rc == 2
        rows = await cache_db.database.fetchall(
            'SELECT contest_id, handle, new_rating FROM rating_change'
            ' ORDER BY contest_id, handle'
        )
        # carol, whom Codeforces no longer gives, is gone; contest 2 is kept.
        assert rows == [(1, 'alice', 1650), (2, 'bob', 1400), (3, 'dave', 1350)]

    async def test_a_failure_while_replacing_changes_keeps_the_old(self, cache_db):
        await cache_db.save_rating_changes(
            [
                self._make_change(contestId=1, handle='alice'),
                self._make_change(contestId=2, handle='bob'),
            ]
        )

        async def replace():
            await cache_db.replace_rating_changes(
                [1, 2],
                [
                    self._make_change(contestId=1, handle='alice', newRating=1),
                    self._make_change(contestId=2, handle='bob', newRating=2),
                ],
            )

        statements = await fails_cleanly_at_every_statement(cache_db.database, replace)

        assert statements == 2  # the deletes, then the saves
        rows = await cache_db.database.fetchall(
            'SELECT handle, new_rating FROM rating_change ORDER BY handle'
        )
        assert rows == [('alice', 1), ('bob', 2)]


class TestProblemset:
    def _make_problem(self, **kwargs):
        defaults = dict(
            contestId=1,
            problemsetName=None,
            index='A',
            name='Test Problem',
            type='PROGRAMMING',
            points=None,
            rating=1500,
            tags=['dp'],
        )
        defaults.update(kwargs)
        return Problem(**defaults)

    async def test_cache_and_fetch(self, cache_db):
        prob = self._make_problem()
        await cache_db.cache_problemset([prob])
        fetched = await cache_db.fetch_problems2()
        assert len(fetched) == 1

    async def test_by_contest(self, cache_db):
        probs = [
            self._make_problem(contestId=1, index='A', name='P1'),
            self._make_problem(contestId=1, index='B', name='P2'),
            self._make_problem(contestId=2, index='A', name='P3'),
        ]
        await cache_db.cache_problemset(probs)
        fetched = await cache_db.fetch_problemset(1)
        assert len(fetched) == 2

    async def test_problemsets_of_many_contests_are_read_in_chunks(self, cache_db):
        # More contests than one query binds; contest 0 has no problems.
        probs = [
            self._make_problem(contestId=contest_id, index=index, name=f'{contest_id}')
            for contest_id in range(1, 1201)
            for index in ('A', 'B')
        ]
        await cache_db.cache_problemset(probs)

        problemsets = await cache_db.fetch_problemsets([0, *range(1, 1201), 7])

        assert sorted(problemsets) == list(range(1, 1201))
        assert [p.index for p in problemsets[7]] == ['A', 'B']
        assert problemsets[1200][0].tags == ['dp']
        assert await cache_db.fetch_problemsets([]) == {}

    async def test_problem_counts(self, cache_db):
        probs = [
            self._make_problem(contestId=1, index='A'),
            self._make_problem(contestId=1, index='B'),
            self._make_problem(contestId=2, index='A'),
        ]
        await cache_db.cache_problemset(probs)

        assert await cache_db.fetch_problem_counts() == {1: 2, 2: 1}

    async def test_clear_all(self, cache_db):
        prob = self._make_problem()
        await cache_db.cache_problemset([prob])
        await cache_db.clear_problemset()
        fetched = await cache_db.fetch_problems2()
        assert len(fetched) == 0

    async def test_clear_by_contest(self, cache_db):
        probs = [
            self._make_problem(contestId=1, index='A', name='P1'),
            self._make_problem(contestId=2, index='A', name='P2'),
        ]
        await cache_db.cache_problemset(probs)
        await cache_db.clear_problemset(contest_id=1)
        fetched = await cache_db.fetch_problems2()
        assert len(fetched) == 1
        assert fetched[0].contestId == 2

    @pytest.mark.parametrize('contest_id', [1, None], ids=['one contest', 'all'])
    async def test_clear_is_committed(self, tmp_path, contest_id):
        path = tmp_path / 'cache.db'
        async with opened(path) as cache_db:
            await cache_db.cache_problemset([self._make_problem()])
            await cache_db.clear_problemset(contest_id=contest_id)
            assert committed_rows(path, 'SELECT name FROM problem2') == []

    async def test_replace(self, tmp_path):
        async with opened(tmp_path / 'cache.db') as cache_db:
            await self.replace_and_check(cache_db, tmp_path / 'cache.db')

    async def replace_and_check(self, cache_db, path):
        await cache_db.cache_problemset(
            [
                self._make_problem(contestId=1, index='A', name='P1'),
                self._make_problem(contestId=1, index='B', name='P2'),
                self._make_problem(contestId=2, index='A', name='Other'),
            ]
        )
        rc = await cache_db.replace_problemset(
            1,
            [
                self._make_problem(contestId=1, index='A', name='P1', rating=1600),
                self._make_problem(contestId=1, index='C', name='P3'),
            ],
        )
        assert rc == 2
        assert sorted(
            committed_rows(path, 'SELECT [index] FROM problem2 WHERE contest_id = 1')
        ) == [('A',), ('C',)]
        fetched = sorted(await cache_db.fetch_problemset(1), key=lambda p: p.index)
        assert [(p.index, p.name, p.rating) for p in fetched] == [
            ('A', 'P1', 1600),
            ('C', 'P3', 1500),
        ]
        assert [p.name for p in await cache_db.fetch_problemset(2)] == ['Other']

    async def test_replace_with_nothing_clears_the_contest(self, cache_db):
        await cache_db.cache_problemset(
            [
                self._make_problem(contestId=1, index='A', name='P1'),
                self._make_problem(contestId=2, index='A', name='Other'),
            ]
        )
        assert await cache_db.replace_problemset(1, []) == 0
        assert await cache_db.fetch_problemset(1) == []
        assert len(await cache_db.fetch_problemset(2)) == 1

    async def test_replace_never_loses_problems_on_an_error(self, cache_db):
        # A problem without a name breaks the replacement halfway, and
        # nothing of it stays, even after another writer's commit.
        await cache_db.cache_problemset(
            [
                self._make_problem(contestId=1, index='A', name='P1'),
                self._make_problem(contestId=1, index='B', name='P2'),
            ]
        )
        with pytest.raises(sqlite3.IntegrityError):
            await cache_db.replace_problemset(
                1,
                [
                    self._make_problem(contestId=1, index='C', name='P3'),
                    self._make_problem(contestId=1, index='D', name=None),
                ],
            )
        await cache_db.cache_contests(
            [(1, 'Round #1', 1000, 7200, 'CF', 'FINISHED', None)]
        )
        names = {p.name for p in await cache_db.fetch_problemset(1)}
        assert names == {'P1', 'P2'}
        assert_no_open_transaction(cache_db.database)

    async def test_a_failure_at_any_step_of_a_replace_leaves_no_trace(self, cache_db):
        await cache_db.cache_problemset(
            [
                self._make_problem(contestId=1, index='A', name='P1'),
                self._make_problem(contestId=1, index='B', name='P2'),
            ]
        )

        async def replace():
            await cache_db.replace_problemset(
                1, [self._make_problem(contestId=1, index='C', name='P3')]
            )

        statements = await fails_cleanly_at_every_statement(cache_db.database, replace)

        assert statements == 2
        assert [p.name for p in await cache_db.fetch_problemset(1)] == ['P3']

    async def test_a_problem_cached_again_is_updated(self, cache_db):
        await cache_db.cache_problemset([self._make_problem(name='Old', rating=800)])
        await cache_db.cache_problemset([self._make_problem(name='New', rating=900)])
        (fetched,) = await cache_db.fetch_problems2()
        assert (fetched.name, fetched.rating) == ('New', 900)

    async def test_empty_check(self, cache_db):
        assert await cache_db.problemset_empty() is True
        prob = self._make_problem()
        await cache_db.cache_problemset([prob])
        assert await cache_db.problemset_empty() is False

    async def test_get_from_contest(self, cache_db):
        probs = [
            self._make_problem(contestId=1, index='A', name='P1'),
            self._make_problem(contestId=1, index='B', name='P2'),
        ]
        await cache_db.cache_problemset(probs)
        fetched = await cache_db.get_problemset_from_contest(1)
        assert len(fetched) == 2


class TestUsersWithContests:
    async def test_get_users_with_n_plus_contests(self, cache_db):
        changes = [
            RatingChange(
                contestId=1,
                contestName='R1',
                handle='alice',
                rank=1,
                ratingUpdateTimeSeconds=1000,
                oldRating=1500,
                newRating=1600,
            ),
            RatingChange(
                contestId=2,
                contestName='R2',
                handle='alice',
                rank=1,
                ratingUpdateTimeSeconds=2000,
                oldRating=1600,
                newRating=1700,
            ),
            RatingChange(
                contestId=1,
                contestName='R1',
                handle='bob',
                rank=2,
                ratingUpdateTimeSeconds=1000,
                oldRating=1500,
                newRating=1400,
            ),
        ]
        await cache_db.save_rating_changes(changes)
        users = await cache_db.get_users_with_more_than_n_contests(0, 2)
        assert 'alice' in users
        assert 'bob' not in users
