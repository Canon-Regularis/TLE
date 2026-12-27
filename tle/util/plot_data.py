"""The data behind the plots, apart from drawing them.

;plot's commands ask Codeforces and the database for what these need (ratings,
solves, rating changes) and pass it in, with the clock, then draw what comes
back. So each rule that decides what a plot shows is tested on its own.
"""

import bisect
import collections
import datetime as dt
import itertools
import math
from collections.abc import Collection, Iterable, Sequence, Sized
from dataclasses import dataclass, field
from typing import Any, Generic, NamedTuple, TypeVar

import numpy as np
import numpy.typing as npt

T = TypeVar('T')

# The most bars ;plot hist draws, shared among the handles plotted.
MAX_HIST_BARS = 40
# How far ;plot visualrank's view reaches past the points it must show, in
# ranks and in rating.
VISUALRANK_MARGIN = 50


# ;plot extreme


@dataclass
class Extremes(Generic[T]):
    """A handle's contests, sorted by what they solved, each with its time."""

    # Contests with a problem solved and one left: (time, easiest unsolved,
    # hardest solved).
    regular: list[tuple[T, int, int]] = field(default_factory=list)
    # Contests with every rated problem solved: (time, hardest solved).
    fullsolves: list[tuple[T, int]] = field(default_factory=list)
    # Contests with no rated problem solved: (time, easiest unsolved).
    nosolves: list[tuple[T, int]] = field(default_factory=list)


def classify_extremes(
    extremes: Iterable[tuple[T, tuple[int | None, int | None]]],
) -> Extremes[T]:
    """Sort each contest's (easiest unsolved, hardest solved) ratings by which
    of them it has. A contest with neither has no rated problems, as
    Codeforces hasn't rated them yet, and is left out.
    """
    result: Extremes[T] = Extremes()
    for t, (mn, mx) in extremes:
        if mn and mx:
            result.regular.append((t, mn, mx))
        elif mx:
            result.fullsolves.append((t, mx))
        elif mn:
            result.nosolves.append((t, mn))
    return result


# ;plot hist


class HistWindow(NamedTuple):
    """The days ;plot hist covers: whole phases ending at ``end``."""

    start: dt.date
    end: dt.date
    phases: int


def hist_window(
    all_times: Iterable[Iterable[dt.datetime]],
    *,
    phase_time: dt.timedelta,
    before: dt.datetime,
    today: dt.datetime,
) -> HistWindow:
    """The window from the first solve's day to tomorrow, or to the filters'
    end if that is sooner, in whole phases counted back from that end.
    ``all_times`` must hold at least one solve.
    """
    dlo = min(itertools.chain.from_iterable(all_times)).date()
    dhi = min(today + dt.timedelta(days=1), before).date()
    phases = math.ceil((dhi - dlo) / phase_time)
    return HistWindow(dhi - phases * phase_time, dhi, phases)


def hist_bin_count(phases: int, handle_count: int) -> int:
    """One bar per phase, at most MAX_HIST_BARS shared among the handles."""
    return min(MAX_HIST_BARS // handle_count, phases)


def count_labels(names: Iterable[str], groups: Iterable[Sized]) -> list[str]:
    """``name: count`` for each name and its group."""
    return [f'{name}: {len(group)}' for name, group in zip(names, groups, strict=False)]


# ;plot centile


def percentile_curve(
    all_ratings: Iterable[int],
) -> tuple[npt.NDArray[Any], npt.NDArray[Any]]:
    """The ratings sorted, and each one's place in that order as a
    percentage: the share of ratings before it, so the second of two equal
    ratings is placed after the first.
    """
    ratings = np.array(sorted(all_ratings))
    n = len(ratings)
    return ratings, 100 * np.arange(n) / n


def percentile_of(ratings: Sequence[int] | npt.NDArray[Any], rating: int) -> float:
    """The percentage of the sorted ``ratings`` below ``rating``."""
    return 100 * bisect.bisect_left(ratings, rating) / len(ratings)


class Limits(NamedTuple):
    xmin: float
    xmax: float
    ymin: float
    ymax: float


def centile_limits(
    marks: Collection[tuple[float, float]],
    *,
    zoom: bool,
    lowest: float,
    highest: float,
) -> Limits:
    """What ;plot centile shows of its (rating, percentile) plane: every
    rating from ``lowest`` to ``highest`` and every percentile, with room for
    the marks' names, or with ``zoom`` just around the marks.
    """
    if marks:
        ymin = min(point[1] for point in marks)
        ymax = max(point[1] for point in marks)
        if zoom:
            ymargin = max(0.5, (ymax - ymin) * 0.1)
            ymin -= ymargin
            ymax += ymargin
        else:
            ymin = min(-1.5, ymin - 8)
            ymax = max(101.5, ymax + 8)
    else:
        ymin, ymax = -1.5, 101.5

    if marks and zoom:
        xmin = min(point[0] for point in marks)
        xmax = max(point[0] for point in marks)
        xmargin = max(20, (xmax - xmin) * 0.1)
        xmin -= xmargin
        xmax += xmargin
    else:
        xmin, xmax = lowest, highest
    return Limits(xmin, xmax, ymin, ymax)


def centile_annotation(
    handle: str, point: tuple[float, float], *, exact: bool, limits: Limits
) -> tuple[str, str, str]:
    """A mark's text and its horizontal and vertical alignment: to the right
    of a mark in the left half of the view, to the left of one in the right.
    """
    text = f'{handle} ({round(point[1], 2)})' if exact else handle
    if point[0] <= (limits.xmax + limits.xmin) // 2:
        return text, 'left', 'top'
    return text, 'right', 'bottom'


# ;plot speed


class Solve(NamedTuple):
    """A problem solved in a contest, from its accepted submission."""

    contest_id: int | None
    seconds: int  # from the contest's start
    rating: int | None
    problem_index: str


class SpeedCurve(NamedTuple):
    """A handle's minutes per solve at each problem rating, sorted by rating
    with an unrated problem first, and each solve's (rating, minutes) point.
    """

    ratings: list[int | None]
    minutes: list[float]
    points: list[list[float]]


def is_subproblem(index: str) -> bool:
    """Whether a problem's index names part of a problem, as C1 and C2 do."""
    return len(index) == 2 and index[1].isdigit()


def speed_curve(
    solves: Iterable[Solve], *, use_median: bool, with_points: bool
) -> SpeedCurve:
    """The average (or median) minutes each solve took at each rating. A
    solve's time runs from the previous solve in its contest, or from the
    contest's start. A part of a problem also counts the time the problem's
    earlier parts took. With ``with_points``, each solve's point too.
    """
    solved_by_contest: dict[int | None, list[Solve]] = collections.defaultdict(list)
    for solve in solves:
        solved_by_contest[solve.contest_id].append(solve)

    time_by_rating: dict[int | None, list[float]] = collections.defaultdict(list)
    for events in solved_by_contest.values():
        solved_subproblems: dict[str, float] = {}
        last_ac_time = 0
        for solve in sorted(events, key=lambda e: e.seconds):
            time_to_solve: float = solve.seconds - last_ac_time
            last_ac_time = solve.seconds
            if is_subproblem(solve.problem_index):
                problem = solve.problem_index[0]
                time_to_solve += solved_subproblems.get(problem, 0)
                solved_subproblems[problem] = time_to_solve
            time_by_rating[solve.rating].append(time_to_solve / 60)

    avg_by_rating: dict[int | None, float] = {}
    points: list[list[float]] = []
    for rating, times in time_by_rating.items():
        if use_median:
            avg_by_rating[rating] = float(np.median(times))
        else:
            avg_by_rating[rating] = sum(times) / len(times)
        if with_points:
            points.extend([float(rating or 0), t] for t in times)

    ratings = sorted(avg_by_rating, key=lambda r: r if r is not None else 0)
    return SpeedCurve(ratings, [avg_by_rating[r] for r in ratings], points)


def speed_max_minutes(curves: Iterable[SpeedCurve]) -> float:
    """The longest time any curve or point reaches, and at least 0."""
    longest: float = 0
    for curve in curves:
        longest = max([longest, *curve.minutes, *(point[1] for point in curve.points)])
    return longest


# ;plot visualrank


def visualrank_limits(
    marks: Collection[tuple[int, int]], *, max_rank: int, zoom: bool
) -> Limits:
    """What ;plot visualrank shows of its (rank, rating change) plane, before
    its margin: with ``zoom`` just the marks, else every rank and the rating
    changes of the marks, and at least -200 to 200.
    """
    if marks and zoom:
        return Limits(
            min(point[0] for point in marks),
            max(point[0] for point in marks),
            min(point[1] for point in marks),
            max(point[1] for point in marks),
        )
    ylim = max(max((abs(point[1]) for point in marks), default=0), 200)
    return Limits(0, max_rank, -ylim, ylim)


def in_visualrank_view(rank: int, delta: int, limits: Limits) -> bool:
    """Whether a (rank, rating change) point is within the view's margin."""
    return (
        limits.xmin - VISUALRANK_MARGIN <= rank <= limits.xmax + VISUALRANK_MARGIN
        and limits.ymin - VISUALRANK_MARGIN <= delta <= limits.ymax + VISUALRANK_MARGIN
    )


# ;plot country


def asked_countries(args: Iterable[str]) -> tuple[str, ...]:
    """The countries named, title-cased, each once and in order. An empty
    argument names none.
    """
    return tuple(dict.fromkeys(country.title() for country in args if country))


def country_bars(counter: collections.Counter[str]) -> tuple[list[str], list[int]]:
    """The countries, most members first, and their counts. Lists, since
    seaborn refuses tuples.
    """
    countries = [country for country, _ in counter.most_common()]
    return countries, [counter[country] for country in countries]


def country_order(
    countries: Iterable[str], counter: collections.Counter[str]
) -> list[str]:
    """The countries that have members, most members first."""
    return sorted(
        (c for c in countries if counter[c]), key=lambda c: counter[c], reverse=True
    )
