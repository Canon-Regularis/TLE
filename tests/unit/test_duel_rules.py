"""Tests for the rules of duels (tle.util.duel_rules), apart from the cog.

The cog asks Codeforces and the database for what these need and passes it
in, with the clock and the random source, so each rule is checked here with
plain values.
"""

import random
from typing import Any

import pytest

from tle.util import duel_rules as rules
from tle.util.db.user_db_conn import DuelType, Winner

START = 1_000_000


# Rating changes


def test_an_even_duel_moves_half_the_constant() -> None:
    assert rules.elo_prob(1500, 1500) == 0.5
    assert rules.elo_delta(1500, 1500, 1) == rules.ELO_CONSTANT / 2
    assert rules.elo_delta(1500, 1500, 0.5) == 0
    assert rules.elo_delta(1500, 1500, 0) == -rules.ELO_CONSTANT / 2


def test_beating_a_stronger_duelist_gains_more() -> None:
    upset = rules.elo_delta(1400, 1800, 1)
    expected = rules.elo_delta(1800, 1400, 1)

    assert upset > rules.ELO_CONSTANT / 2 > expected > 0
    # What one gains, the other loses.
    assert rules.elo_delta(1800, 1400, 0) == pytest.approx(-upset)


@pytest.mark.parametrize(
    ('winner', 'score'),
    [(Winner.CHALLENGER, 1), (Winner.CHALLENGEE, 1), (Winner.DRAW, 0.5)],
)
def test_the_first_duelist_of_a_change_scores(winner: Winner, score: float) -> None:
    assert rules.score_for(winner) == score


@pytest.mark.parametrize(
    ('winner', 'score'),
    [
        (Winner.CHALLENGER, 1),
        (Winner.CHALLENGEE, 0),
        (Winner.DRAW, 0.5),
        # As stored: an int, and a duel with no winner counts as a draw.
        (1, 1),
        (2, 0),
        (None, 0.5),
    ],
)
def test_the_challenger_scores(winner: object, score: float) -> None:
    assert rules.challenger_score(winner) == score


# Challenging again


@pytest.mark.parametrize(
    ('ended', 'now', 'left'),
    [
        (None, START, None),  # never challenged unaccepted
        (START, START, 600),
        (START, START + 599.5, 0.5),
        (START, START + 600, None),  # the wait is over
        (START, START + 1000, None),
    ],
)
def test_the_wait_before_challenging_again(
    ended: float | None, now: float, left: float | None
) -> None:
    assert rules.rechallenge_wait(ended, now, 600) == left


@pytest.mark.parametrize(
    ('wait', 'shown'),
    [(0.2, 1), (59, 59), (59.5, 60), (60, 60), (61, 120), (599.5, 600)],
)
def test_a_wait_is_shown_rounded_up(wait: float, shown: int) -> None:
    assert rules.shown_wait(wait) == shown


# The rating and type of a challenge


@pytest.mark.parametrize(
    ('ratings', 'suggested'),
    [
        ((1900, 2100), 1500),  # from the lower rating
        ((1949, 3000), 1500),
        ((1951, 3000), 1600),
        # round() rounds halves to even.
        ((1650, 2000), 1200),
        ((1750, 2000), 1400),
        ((None, 2000), 800),  # unrated counts as 0, kept at the lowest
        ((4000, 4000), 3500),  # kept at the highest
    ],
)
def test_the_suggested_rating(ratings: tuple[int | None, ...], suggested: int) -> None:
    assert rules.suggested_rating(ratings, -400, 800, 3500) == suggested


@pytest.mark.parametrize(
    ('rating', 'tags', 'bantags', 'dtype'),
    [
        (1500, [], [], DuelType.OFFICIAL),
        (1200, [], [], DuelType.OFFICIAL),  # easier is still official
        (1600, [], [], DuelType.UNOFFICIAL),  # above the suggested rating
        (1500, ['dp'], [], DuelType.UNOFFICIAL),
        (1500, [], ['math'], DuelType.UNOFFICIAL),
    ],
)
def test_the_duel_type(
    rating: int, tags: list[str], bantags: list[str], dtype: DuelType
) -> None:
    assert rules.duel_type(rating, 1500, tags, bantags) is dtype


# Choosing the problem


def test_every_tried_problem_counts_but_one_that_didn_t_compile(
    make_problem: Any, make_submission: Any
) -> None:
    def sub(name: str, verdict: str) -> Any:
        return make_submission(problem=make_problem(name=name), verdict=verdict)

    submissions = [
        [sub('solved', 'OK'), sub('failed', 'WRONG_ANSWER')],
        [sub('uncompiled', 'COMPILATION_ERROR'), sub('judging', 'TESTING')],
    ]

    assert rules.tried_problem_names(submissions) == {'solved', 'failed', 'judging'}


@pytest.mark.parametrize(
    ('name', 'fresh'),
    [('new', True), ('tried', False), ('seen', False)],  # seen: an earlier duel
)
def test_a_problem_is_fresh(make_problem: Any, name: str, fresh: bool) -> None:
    problem = make_problem(name=name)

    assert rules.is_fresh(problem, tried={'tried'}, seen={'seen'}) is fresh


@pytest.mark.parametrize(
    ('tags', 'wanted', 'left_out', 'kept'),
    [
        (['dp'], [], [], True),
        (['dp', 'math'], ['dp'], [], True),
        (['dynamic programming'], ['dynamic'], [], True),  # a part of a tag
        (['math'], ['dp'], [], False),
        (['dp'], ['dp', 'math'], [], False),  # every tag asked for
        (['dp', 'math'], [], ['math'], False),
    ],
)
def test_a_problem_has_the_tags(
    make_problem: Any,
    tags: list[str],
    wanted: list[str],
    left_out: list[str],
    kept: bool,
) -> None:
    problem = make_problem(tags=tags)

    assert rules.has_tags(problem, wanted, left_out) is kept


def test_the_hardest_rating_with_a_candidate_is_chosen(make_problem: Any) -> None:
    problems = [
        make_problem(name='too hard', rating=1700),
        make_problem(name='taken', rating=1600),
        make_problem(name='a', rating=1500),
        make_problem(name='unrated', rating=None),
        make_problem(name='b', rating=1500),
        make_problem(name='easy', rating=1400),
    ]
    asked: list[str] = []

    def is_candidate(problem: Any) -> bool:
        asked.append(problem.name)
        return problem.name != 'taken'

    chosen = rules.hardest_candidates(problems, 1600, is_candidate)

    assert [problem.name for problem in chosen] == ['a', 'b']
    # One rating at a time, hardest first, stopping at the first with any:
    # the easier ones are never asked about.
    assert asked == ['taken', 'a', 'b']


def test_no_candidate_at_any_rating_leaves_none(make_problem: Any) -> None:
    problems = [make_problem(rating=1200), make_problem(rating=None)]

    assert rules.hardest_candidates(problems, 1600, lambda problem: False) == []
    assert rules.hardest_candidates([], 1600, lambda problem: True) == []


def test_the_pick_is_the_larger_of_two_draws() -> None:
    draws = iter([1, 3])

    assert rules.pick_index(5, lambda stop: next(draws)) == 3


def test_picks_lean_towards_newer_problems() -> None:
    source = random.Random(72)
    picks = [rules.pick_index(4, source.randrange) for _ in range(4000)]

    assert set(picks) == {0, 1, 2, 3}
    # P(max of two draws = k) = (2k + 1) / 16.
    counts = [picks.count(k) for k in range(4)]
    assert counts == sorted(counts)
    assert counts[3] > 3 * counts[0]


# Judging a duel


def _solve_time(make_problem: Any, make_submission: Any, *subs: Any) -> Any:
    return rules.first_solve_time(
        [
            make_submission(
                problem=make_problem(contestId=contest, index=index),
                verdict=verdict,
                creationTimeSeconds=at,
            )
            for contest, index, verdict, at in subs
        ],
        contest_id=1,
        index='A',
        start_time=START,
    )


def test_the_first_accepted_submission_since_the_start_counts(
    make_problem: Any, make_submission: Any
) -> None:
    solve_time = _solve_time(
        make_problem,
        make_submission,
        (1, 'A', 'OK', START + 90),
        (1, 'A', 'OK', START + 30),
        (1, 'A', 'WRONG_ANSWER', START + 10),
        (1, 'A', 'OK', START - 1),  # before the duel began
        (1, 'B', 'OK', START + 5),  # another problem
        (2, 'A', 'OK', START + 5),  # another contest's A
    )

    assert solve_time == START + 30


def test_a_submission_sent_at_the_start_counts(
    make_problem: Any, make_submission: Any
) -> None:
    assert _solve_time(make_problem, make_submission, (1, 'A', 'OK', START)) == START


def test_unsolved_is_none(make_problem: Any, make_submission: Any) -> None:
    assert _solve_time(make_problem, make_submission) is None
    assert (
        _solve_time(make_problem, make_submission, (1, 'A', 'WRONG_ANSWER', START))
        is None
    )


def test_a_submission_being_judged_holds_the_result(
    make_problem: Any, make_submission: Any
) -> None:
    solve_time = _solve_time(
        make_problem,
        make_submission,
        (1, 'A', 'OK', START + 10),
        (1, 'A', 'TESTING', START + 20),
    )

    assert solve_time == rules.JUDGING


def test_judging_from_before_the_start_is_ignored(
    make_problem: Any, make_submission: Any
) -> None:
    solve_time = _solve_time(
        make_problem,
        make_submission,
        (1, 'A', 'TESTING', START - 5),
        (1, 'A', 'OK', START + 10),
    )

    assert solve_time == START + 10


def test_the_problem_is_compared_as_text(
    make_problem: Any, make_submission: Any
) -> None:
    # The index is stored in a column of numbers: 1 for a problem '1'.
    submission = make_submission(
        problem=make_problem(contestId=1, index='1'), creationTimeSeconds=START
    )

    solve_time = rules.first_solve_time(
        [submission], contest_id='1', index=1, start_time=START
    )

    assert solve_time == START


@pytest.mark.parametrize(
    ('challenger', 'challengee', 'result'),
    [
        (None, None, None),
        (rules.JUDGING, None, rules.JUDGING),
        (None, rules.JUDGING, rules.JUDGING),
        # A submission being judged holds even a solve by the other.
        (START, rules.JUDGING, rules.JUDGING),
        (
            START + 5,
            None,
            rules.DuelResult(Winner.CHALLENGER, START + 5, both_solved=False, margin=0),
        ),
        (
            None,
            START + 5,
            rules.DuelResult(Winner.CHALLENGEE, START + 5, both_solved=False, margin=0),
        ),
        (
            START + 5,
            START + 65,
            rules.DuelResult(Winner.CHALLENGER, START + 5, both_solved=True, margin=60),
        ),
        (
            START + 65,
            START + 5,
            rules.DuelResult(Winner.CHALLENGEE, START + 5, both_solved=True, margin=60),
        ),
        # In the same second: a draw.
        (
            START + 5,
            START + 5,
            rules.DuelResult(Winner.DRAW, START + 5, both_solved=True, margin=0),
        ),
    ],
)
def test_judge(challenger: Any, challengee: Any, result: Any) -> None:
    assert rules.judge(challenger, challengee) == result


# Draws, invalidating and opponents


@pytest.mark.parametrize(
    ('now', 'left'),
    [(START, 600), (START + 599, 1), (START + 600, None), (START + 900, None)],
)
def test_the_wait_before_a_draw_can_be_offered(now: float, left: float | None) -> None:
    assert rules.draw_wait(START, now, 600) == left


@pytest.mark.parametrize(
    ('now', 'allowed'),
    [(START, True), (START + 120, True), (START + 120.5, False)],
)
def test_a_duel_can_be_invalidated_only_at_first(now: float, allowed: bool) -> None:
    assert rules.may_invalidate(START, now, 120) is allowed


def test_the_opponent_is_the_other_duelist() -> None:
    assert rules.opponent_id(1, 2, me=1) == 2
    assert rules.opponent_id(1, 2, me=2) == 1
