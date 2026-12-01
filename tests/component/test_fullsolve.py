"""Tests for ;fullsolve (tle.cogs.codeforces): the contests a member has partly
solved, from the problems that the cache holds for each contest.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands

from tle.cogs.codeforces import Codeforces, CodeforcesCogError
from tle.util import codeforces_api as cf, codeforces_common as cf_common, paginator


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[paginator.Page]:
    """Every page that paginate is given."""
    given: list[paginator.Page] = []

    async def paginate(channel: Any, sent: list[paginator.Page], **kwargs: Any) -> None:
        given.extend(sent)

    monkeypatch.setattr(paginator, 'paginate', paginate)
    return given


async def test_fullsolve_counts_each_contests_problems_at_once(
    make_contest: Any,
    make_problem: Any,
    make_submission: Any,
    pages: list[paginator.Page],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Contest 3 has no problems stored, so it isn't listed, however many are
    # solved in it.
    contests = {
        contest_id: make_contest(
            id=contest_id,
            name=f'Codeforces Round #{contest_id}',
            startTimeSeconds=1000 * contest_id,
        )
        for contest_id in (1, 2, 3)
    }
    solved = [
        make_problem(contestId=contest_id, index=index, name=f'{contest_id}{index}')
        for contest_id, index in ((1, 'A'), (2, 'A'), (2, 'B'), (3, 'A'))
    ]
    bot = MagicMock()
    bot.cf_cache.contest_cache.get_contests_in_phase.return_value = list(
        contests.values()
    )
    bot.cf_cache.contest_cache.get_contest.side_effect = contests.__getitem__
    bot.cf_cache.problemset_cache.problem_to_contests = {
        (problem.name, contests[problem.contestId].startTimeSeconds): [
            problem.contestId
        ]
        for problem in solved
    }
    counts = AsyncMock(return_value={1: 4, 2: 3})
    bot.cf_cache.problemset_cache.get_problem_counts = counts
    one_contest = AsyncMock(side_effect=AssertionError('one contest at a time'))
    bot.cf_cache.problemset_cache.get_problemset = one_contest
    monkeypatch.setattr(
        cf_common, 'resolve_handles', AsyncMock(return_value=['tourist'])
    )
    monkeypatch.setattr(
        cf.user,
        'status',
        AsyncMock(
            return_value=[
                make_submission(contestId=p.contestId, problem=p) for p in solved
            ]
        ),
    )
    ctx = MagicMock(spec=commands.Context)
    ctx.author = MagicMock(spec=discord.Member)

    await Codeforces.fullsolve.callback(Codeforces(bot), ctx)

    counts.assert_awaited_once_with()
    [(message, embed)] = pages
    assert message == 'Fullsolve list for `tourist`'
    # Fewest problems left first.
    assert [
        line.split('\N{EN SPACE}')[1] for line in embed.description.splitlines()
    ] == [
        '[2/3]',
        '[1/4]',
    ]


async def test_fullsolve_without_stored_problems_lists_nothing(
    make_contest: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = MagicMock()
    bot.cf_cache.contest_cache.get_contests_in_phase.return_value = [make_contest()]
    bot.cf_cache.problemset_cache.get_problem_counts = AsyncMock(return_value={})
    monkeypatch.setattr(
        cf_common, 'resolve_handles', AsyncMock(return_value=['tourist'])
    )
    monkeypatch.setattr(cf.user, 'status', AsyncMock(return_value=[]))

    with pytest.raises(CodeforcesCogError, match='no contests to fullsolve'):
        await Codeforces.fullsolve.callback(Codeforces(bot), MagicMock())
