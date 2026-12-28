"""Tests for tle.util.contest_format: how /clist, ;ranklist and reminders
show a contest.
"""

import datetime as dt

from tle.util import contest_format
from tle.util.codeforces_api import Contest


def contest(duration: int) -> Contest:
    return Contest(
        id=1,
        name='Codeforces Round 1',
        startTimeSeconds=1_700_000_000,  # 14 November 2023, 22:13:20 UTC
        durationSeconds=duration,
        type='CF',
        phase='BEFORE',
        preparedBy=None,
    )


def test_a_contest_under_a_day_shows_its_hours_and_minutes() -> None:
    assert contest_format.duration_format(contest(2 * 3600 + 30 * 60)) == '2h 30m'


def test_a_contest_of_days_shows_them_first() -> None:
    assert contest_format.duration_format(contest(3 * 86400 + 3600)) == '3d 1h 0m'


def test_the_start_shows_in_the_time_zone_given() -> None:
    start = contest_format.start_time_format(contest(7200), dt.timezone.utc)

    assert start == '14 Nov 23, 22:13 UTC'
