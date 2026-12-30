"""The rules of duels, apart from Discord, the database and Codeforces.

The duel cog asks for what these need (submissions, ratings, the clock and
the random source) and passes it in, so each rule is tested on its own.
"""

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence, Set
from dataclasses import dataclass
from typing import Literal, TypeAlias

from tle.util import codeforces_api as cf
from tle.util.db.user_db_conn import DuelType, Winner

ELO_CONSTANT = 60

# A submission to the duel's problem that Codeforces is still judging.
JUDGING: Literal['judging'] = 'judging'
# When a duelist solved the duel's problem: the time of their first accepted
# submission, JUDGING, or None if they haven't solved it.
SolveTime: TypeAlias = int | Literal['judging'] | None


def elo_prob(player: float, opponent: float) -> float:
    """The chance that ``player`` beats ``opponent``, by their ratings."""
    return (1 + 10 ** ((opponent - player) / 400)) ** -1


def elo_delta(player: float, opponent: float, win: float) -> float:
    """How much ``player``'s rating changes for scoring ``win`` against
    ``opponent``: 1 for a win, 0.5 for a draw, 0 for a loss.
    """
    return ELO_CONSTANT * (win - elo_prob(player, opponent))


def rechallenge_wait(ended: float | None, now: float, wait: float) -> float | None:
    """The seconds left before a challenger may challenge the same member
    again, after their last challenge ``ended`` unaccepted; None if they may.
    """
    if ended is None:
        return None
    left = ended + wait - now
    return left if left > 0 else None


def shown_wait(wait: float) -> int:
    """``wait`` seconds as shown: rounded up, to the minute once it is a
    minute or more.
    """
    return math.ceil(wait) if wait < 60 else math.ceil(wait / 60) * 60


def suggested_rating(
    cf_ratings: Iterable[int | None], delta: int, low: int, high: int
) -> int:
    """The rating a challenge gets unless one is given: ``delta`` from the
    lower Codeforces rating (an unrated duelist counts as 0), rounded to the
    hundred (halves to even, as ``round`` does), and kept from ``low`` to
    ``high``.
    """
    lowest = min(rating or 0 for rating in cf_ratings)
    return min(max(round(lowest, -2) + delta, low), high)


def duel_type(
    rating: int, suggested: int, tags: Sequence[str], bantags: Sequence[str]
) -> DuelType:
    """Unofficial above the suggested rating or with tags, so that duelists
    can't choose a duel that suits them and be rated on it.
    """
    if rating > suggested or tags or bantags:
        return DuelType.UNOFFICIAL
    return DuelType.OFFICIAL


def tried_problem_names(submissions: Iterable[Iterable[cf.Submission]]) -> set[str]:
    """The problems either duelist has tried: every submission counts but one
    that didn't compile.
    """
    return {
        sub.problem.name
        for subs in submissions
        for sub in subs
        if sub.verdict != 'COMPILATION_ERROR'
    }


def is_fresh(problem: cf.Problem, *, tried: Set[str], seen: Set[str]) -> bool:
    """Whether neither duelist has tried ``problem`` or had it in a duel
    before.
    """
    return problem.name not in tried and problem.name not in seen


def has_tags(problem: cf.Problem, tags: Sequence[str], bantags: Sequence[str]) -> bool:
    """Whether ``problem`` has every tag asked for and none left out."""
    return problem.matches_all_tags(tags) and not problem.matches_any_tag(bantags)


def hardest_candidates(
    problems: Iterable[cf.Problem],
    max_rating: int,
    is_candidate: Callable[[cf.Problem], bool],
) -> list[cf.Problem]:
    """The candidates of the hardest rating up to ``max_rating`` that has
    any; empty if none has. Unrated problems never count. ``is_candidate``
    is asked of one rating's problems at a time, hardest first.
    """
    by_rating: defaultdict[int, list[cf.Problem]] = defaultdict(list)
    for problem in problems:
        if problem.rating is not None and problem.rating <= max_rating:
            by_rating[problem.rating].append(problem)
    for _, rated in sorted(by_rating.items(), reverse=True):
        candidates = [problem for problem in rated if is_candidate(problem)]
        if candidates:
            return candidates
    return []


def pick_index(count: int, randrange: Callable[[int], int]) -> int:
    """A random index below ``count``, leaning towards the end: the larger
    of two draws. The candidates are sorted oldest first, so newer problems
    are likelier.
    """
    return max(randrange(count) for _ in range(2))


def first_solve_time(
    submissions: Iterable[cf.Submission],
    *,
    contest_id: int | None,
    index: str | None,
    start_time: float,
) -> SolveTime:
    """When the duel's problem was solved, from one duelist's submissions:
    only those sent once the duel began count. The problem is compared as
    text, as its index is stored in a column of numbers.
    """
    subs = [
        sub
        for sub in submissions
        if sub.verdict in ('OK', 'TESTING')
        and str(sub.problem.contestId) == str(contest_id)
        and str(sub.problem.index) == str(index)
        and sub.creationTimeSeconds >= start_time
    ]
    if not subs:
        return None
    if any(sub.verdict == 'TESTING' for sub in subs):
        return JUDGING
    return min(sub.creationTimeSeconds for sub in subs)


@dataclass(frozen=True)
class DuelResult:
    """How a duel ended."""

    winner: Winner
    # When it was decided: the first solve.
    finish_time: int
    both_solved: bool
    # The seconds by which the winner was faster; 0 unless both solved.
    margin: int


def judge(
    challenger: SolveTime, challengee: SolveTime
) -> DuelResult | Literal['judging'] | None:
    """The result of a duel by when each duelist solved its problem: JUDGING
    while a submission is being judged, None while neither has solved it.
    Solving it first wins, and at the same second it is a draw.
    """
    if challenger == JUDGING or challengee == JUDGING:
        return JUDGING
    if challenger is not None and challengee is not None:
        if challenger == challengee:
            return DuelResult(Winner.DRAW, challenger, both_solved=True, margin=0)
        first = challenger < challengee
        return DuelResult(
            Winner.CHALLENGER if first else Winner.CHALLENGEE,
            min(challenger, challengee),
            both_solved=True,
            margin=abs(challengee - challenger),
        )
    if challenger is not None:
        return DuelResult(Winner.CHALLENGER, challenger, both_solved=False, margin=0)
    if challengee is not None:
        return DuelResult(Winner.CHALLENGEE, challengee, both_solved=False, margin=0)
    return None


def score_for(winner: Winner) -> float:
    """The score the first duelist of a rating change gets: the winner, or
    either for a draw.
    """
    return 0.5 if winner is Winner.DRAW else 1


def challenger_score(winner: int) -> float:
    """The challenger's score in a duel that ``winner`` won, as stored: an
    int, which is a draw unless it names a duelist.
    """
    if winner == Winner.CHALLENGER:
        return 1
    if winner == Winner.CHALLENGEE:
        return 0
    return 0.5


def draw_wait(start_time: float, now: float, no_draw: float) -> float | None:
    """The seconds left before a draw may be offered in a duel that began at
    ``start_time``; None once it may.
    """
    if now - start_time < no_draw:
        return start_time + no_draw - now
    return None


def may_invalidate(start_time: float, now: float, window: float) -> bool:
    """Whether a duelist may still invalidate a duel that began at
    ``start_time``: only in its first ``window`` seconds.
    """
    return now - start_time <= window


def opponent_id(challenger: int, challengee: int, me: int) -> int:
    """The other duelist of a duel, for duelist ``me``."""
    return challengee if me == challenger else challenger
