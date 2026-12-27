"""Tests for the data behind the plots (tle.util.plot_data), apart from drawing.

The plot commands ask Codeforces and the database for what these need and
pass it in, with the clock, so each rule is checked here with plain values.
"""

import collections
import datetime as dt

import pytest

from tle.util import plot_data as plots

# ;plot extreme


def test_contests_sort_by_what_was_solved() -> None:
    result = plots.classify_extremes(
        [
            (1, (1500, 1200)),
            (2, (None, 1900)),
            (3, (800, None)),
            (4, (None, None)),
        ]
    )
    assert result.regular == [(1, 1500, 1200)]
    assert result.fullsolves == [(2, 1900)]
    assert result.nosolves == [(3, 800)]


def test_no_contests_leave_nothing_to_plot() -> None:
    result: plots.Extremes[int] = plots.classify_extremes([])
    assert (result.regular, result.fullsolves, result.nosolves) == ([], [], [])


# ;plot hist

DAY = dt.timedelta(days=1)


def test_the_window_runs_to_tomorrow_in_whole_phases() -> None:
    first = dt.datetime(2024, 1, 1, 15)
    today = dt.datetime(2024, 1, 10, 9)
    window = plots.hist_window(
        [[dt.datetime(2024, 1, 5)], [first]],
        phase_time=7 * DAY,
        before=dt.datetime(2100, 1, 1),
        today=today,
    )
    # 1 Jan to 11 Jan is 10 days: two weeks, counted back from 11 Jan.
    assert window == plots.HistWindow(dt.date(2023, 12, 28), dt.date(2024, 1, 11), 2)


def test_the_window_ends_at_the_filters_end_if_sooner() -> None:
    window = plots.hist_window(
        [[dt.datetime(2024, 1, 1)]],
        phase_time=DAY,
        before=dt.datetime(2024, 1, 4, 12),
        today=dt.datetime(2024, 6, 1),
    )
    assert window == plots.HistWindow(dt.date(2024, 1, 1), dt.date(2024, 1, 4), 3)


def test_a_solve_today_gets_one_phase() -> None:
    window = plots.hist_window(
        [[dt.datetime(2024, 1, 10, 23)]],
        phase_time=DAY,
        before=dt.datetime(2100, 1, 1),
        today=dt.datetime(2024, 1, 10, 23, 30),
    )
    assert window == plots.HistWindow(dt.date(2024, 1, 10), dt.date(2024, 1, 11), 1)


def test_the_window_needs_a_solve() -> None:
    with pytest.raises(ValueError):
        plots.hist_window(
            [[], []],
            phase_time=DAY,
            before=dt.datetime(2100, 1, 1),
            today=dt.datetime(2024, 1, 1),
        )


@pytest.mark.parametrize(
    ('phases', 'handles', 'bars'),
    [(3, 1, 3), (40, 1, 40), (41, 1, 40), (100, 3, 13), (5, 3, 5), (100, 5, 8)],
)
def test_bars_are_one_a_phase_up_to_a_shared_cap(
    phases: int, handles: int, bars: int
) -> None:
    assert plots.hist_bin_count(phases, handles) == bars


def test_labels_count_each_group() -> None:
    assert plots.count_labels(['a', '_b'], [[1, 2], []]) == ['a: 2', '_b: 0']


# ;plot centile


def test_the_curve_gives_each_rating_s_place_in_sorted_order() -> None:
    ratings, perc = plots.percentile_curve([1900, 1200, 1500, 1500])
    assert list(ratings) == [1200, 1500, 1500, 1900]
    assert list(perc) == [0, 25, 50, 75]


def test_an_empty_curve_is_empty() -> None:
    ratings, perc = plots.percentile_curve([])
    assert len(ratings) == len(perc) == 0


def test_a_rating_s_percentile_counts_those_strictly_below() -> None:
    ratings = [1200, 1500, 1500, 1900]
    assert plots.percentile_of(ratings, 1500) == 25
    assert plots.percentile_of(ratings, 1100) == 0
    assert plots.percentile_of(ratings, 1901) == 100


def test_without_marks_the_view_is_every_rating_and_percentile() -> None:
    for zoom in (False, True):
        assert plots.centile_limits(
            [], zoom=zoom, lowest=0, highest=3500
        ) == plots.Limits(0, 3500, -1.5, 101.5)


def test_marks_near_the_edge_widen_the_view() -> None:
    limits = plots.centile_limits(
        [(3000, 99.0), (1000, 2.0)], zoom=False, lowest=0, highest=3500
    )
    assert limits == plots.Limits(0, 3500, -6, 107)


def test_marks_in_the_middle_keep_the_whole_view() -> None:
    limits = plots.centile_limits([(1500, 50.0)], zoom=False, lowest=0, highest=3500)
    assert limits == plots.Limits(0, 3500, -1.5, 101.5)


def test_zoom_frames_the_marks_with_a_margin() -> None:
    limits = plots.centile_limits(
        [(1000, 10.0), (2000, 60.0)], zoom=True, lowest=0, highest=3500
    )
    assert limits == plots.Limits(900, 2100, 5, 65)


def test_zoom_on_one_mark_keeps_at_least_a_margin() -> None:
    limits = plots.centile_limits([(1500, 40.0)], zoom=True, lowest=0, highest=3500)
    assert limits == plots.Limits(1480, 1520, 39.5, 40.5)


def test_a_mark_s_name_faces_the_middle() -> None:
    # The middle, 1500.5, is floored to 1500.
    limits = plots.Limits(0, 3001, 0, 100)
    point = (1500.0, 41.236)
    assert plots.centile_annotation('a', point, exact=False, limits=limits) == (
        'a',
        'left',
        'top',
    )
    assert plots.centile_annotation(
        'a', (1500.25, 41.236), exact=False, limits=limits
    ) == ('a', 'right', 'bottom')
    assert plots.centile_annotation(
        'a', (1501.0, 41.236), exact=True, limits=limits
    ) == ('a (41.24)', 'right', 'bottom')


# ;plot speed


def solve(
    contest: int | None, seconds: int, rating: int | None, index: str
) -> plots.Solve:
    return plots.Solve(contest, seconds, rating, index)


def test_each_solve_runs_from_the_previous_one_in_its_contest() -> None:
    curve = plots.speed_curve(
        [
            solve(1, 1200, 1500, 'B'),
            solve(1, 600, 1200, 'A'),
            solve(2, 1800, 1500, 'A'),
        ],
        use_median=False,
        with_points=False,
    )
    # A took 10 minutes; B 10 after it; contest 2's took 30 from the start.
    assert curve == plots.SpeedCurve([1200, 1500], [10, 20], [])


def test_a_part_counts_its_earlier_parts() -> None:
    curve = plots.speed_curve(
        [
            solve(1, 600, 1500, 'C1'),
            solve(1, 1200, 1900, 'C2'),
            solve(1, 1800, 2100, 'D'),
            solve(1, 2400, 2200, 'E10'),
        ],
        use_median=False,
        with_points=False,
    )
    # C2 counts C1's 10 minutes too; D and E10 are whole problems.
    assert curve.minutes == [10, 20, 10, 10]


def test_a_part_counts_every_earlier_part_of_its_own_contest() -> None:
    curve = plots.speed_curve(
        [
            solve(1, 600, 1500, 'C1'),
            solve(1, 1200, 1600, 'C2'),
            solve(1, 1800, 1700, 'C3'),
            solve(2, 300, 1800, 'C2'),
        ],
        use_median=False,
        with_points=False,
    )
    # C3 counts C1's and C2's 20 minutes; contest 2's C2 counts no C1.
    assert curve.minutes == [10, 20, 30, 5]


def test_the_median_is_used_when_asked() -> None:
    solves = [
        solve(1, 60, 800, 'A'),
        solve(2, 120, 800, 'A'),
        solve(3, 900, 800, 'A'),
    ]
    assert plots.speed_curve(solves, use_median=False, with_points=False).minutes == [6]
    assert plots.speed_curve(solves, use_median=True, with_points=False).minutes == [2]


def test_an_unrated_problem_comes_first_and_points_at_zero() -> None:
    curve = plots.speed_curve(
        [solve(1, 600, 1200, 'A'), solve(1, 1200, None, 'B')],
        use_median=False,
        with_points=True,
    )
    assert curve.ratings == [None, 1200]
    assert curve.minutes == [10, 10]
    assert curve.points == [[1200.0, 10], [0.0, 10]]


def test_the_ylimit_covers_lines_and_points() -> None:
    low = plots.SpeedCurve([800], [5.0], [[800.0, 2.0], [800.0, 8.0]])
    high = plots.SpeedCurve([1500], [7.0], [])
    assert plots.speed_max_minutes([low, high]) == 8
    assert plots.speed_max_minutes([high]) == 7
    assert plots.speed_max_minutes([plots.SpeedCurve([], [], [])]) == 0


def test_subproblems_are_a_letter_and_a_digit() -> None:
    assert plots.is_subproblem('C1')
    assert not plots.is_subproblem('C')
    assert not plots.is_subproblem('CD')
    assert not plots.is_subproblem('E10')


# ;plot visualrank


def test_the_unzoomed_view_shows_every_rank_and_at_least_200() -> None:
    assert plots.visualrank_limits([], max_rank=900, zoom=False) == plots.Limits(
        0, 900, -200, 200
    )
    assert plots.visualrank_limits(
        [(10, 50), (20, -350)], max_rank=900, zoom=False
    ) == plots.Limits(0, 900, -350, 350)


def test_zoom_frames_the_marks() -> None:
    assert plots.visualrank_limits(
        [(10, 50), (300, -20)], max_rank=900, zoom=True
    ) == plots.Limits(10, 300, -20, 50)
    # With no mark, zoom has nothing to frame.
    assert plots.visualrank_limits([], max_rank=900, zoom=True) == plots.Limits(
        0, 900, -200, 200
    )


def test_points_count_within_the_margin() -> None:
    limits = plots.Limits(10, 300, -20, 50)
    m = plots.VISUALRANK_MARGIN
    assert plots.in_visualrank_view(10 - m, -20 - m, limits)
    assert plots.in_visualrank_view(300 + m, 50 + m, limits)
    assert not plots.in_visualrank_view(9 - m, 0, limits)
    assert not plots.in_visualrank_view(301 + m, 0, limits)
    assert not plots.in_visualrank_view(100, -21 - m, limits)
    assert not plots.in_visualrank_view(100, 51 + m, limits)


# ;plot country


def test_countries_asked_are_title_cased_once_each() -> None:
    assert plots.asked_countries(['poland', '', 'united kingdom', 'POLAND']) == (
        'Poland',
        'United Kingdom',
    )


def test_bars_go_most_members_first() -> None:
    counter = collections.Counter(['Poland', 'Japan', 'Japan', 'Chile'])
    countries, counts = plots.country_bars(counter)
    assert countries == ['Japan', 'Poland', 'Chile']
    assert counts == [2, 1, 1]
    assert isinstance(countries, list) and isinstance(counts, list)


def test_the_order_skips_countries_with_no_members() -> None:
    counter = collections.Counter(['Poland', 'Japan', 'Japan'])
    assert plots.country_order(['Poland', 'Chile', 'Japan'], counter) == [
        'Japan',
        'Poland',
    ]
