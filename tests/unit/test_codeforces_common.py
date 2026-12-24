"""Tests for tle.util.codeforces_common — pure functions only.

We skip anything that depends on discord globals, bot state, or discord.ext.commands.
"""

import asyncio
import json
import logging
import time
from types import SimpleNamespace

import pytest

from tle import constants
from tle.util import codeforces_api as cf, codeforces_common
from tle.util.codeforces_common import (
    ParamParseError,
    SubFilter,
    _load_contest_writers,
    days_ago,
    filter_flags,
    fix_urls,
    is_nonstandard_contest,
    negate_flags,
    parse_date,
    parse_rating,
    parse_tags,
    pretty_time_format,
    submissions_following_renames,
    time_format,
)


class TestTimeFormat:
    def test_zero(self):
        assert time_format(0) == (0, 0, 0, 0)

    def test_full_day(self):
        assert time_format(86400) == (1, 0, 0, 0)

    def test_mixed(self):
        assert time_format(90061) == (1, 1, 1, 1)

    def test_only_seconds(self):
        assert time_format(45) == (0, 0, 0, 45)

    def test_hours_and_minutes(self):
        assert time_format(3661) == (0, 1, 1, 1)


class TestPrettyTimeFormat:
    def test_default(self):
        result = pretty_time_format(90061)
        assert '1 day' in result
        assert '1 hour' in result
        assert '1 minute' in result

    def test_zero(self):
        result = pretty_time_format(0)
        assert '0 seconds' in result

    def test_shorten(self):
        result = pretty_time_format(86400, shorten=True)
        assert '1d' in result

    def test_only_most_significant(self):
        result = pretty_time_format(90061, only_most_significant=True)
        assert 'day' in result
        assert 'hour' not in result

    def test_always_seconds(self):
        result = pretty_time_format(3600, always_seconds=True)
        assert 'second' in result

    def test_singular(self):
        result = pretty_time_format(3600)
        assert '1 hour' in result

    def test_plural(self):
        result = pretty_time_format(7200)
        assert '2 hours' in result


class TestDaysAgo:
    def test_today(self):
        assert days_ago(time.time()) == 'today'

    def test_yesterday(self):
        assert days_ago(time.time() - 86400) == 'yesterday'

    def test_multiple_days(self):
        result = days_ago(time.time() - 5 * 86400)
        assert '5 days ago' in result


class TestParseDate:
    def test_8_char(self):
        result = parse_date('01012020')
        assert result > 0

    def test_6_char(self):
        result = parse_date('012020')
        assert result > 0

    def test_4_char(self):
        result = parse_date('2020')
        assert result > 0

    def test_invalid(self):
        with pytest.raises(ParamParseError):
            parse_date('abc')

    def test_invalid_length(self):
        with pytest.raises(ParamParseError):
            parse_date('12345')


class TestParseTags:
    def test_basic(self):
        tags = parse_tags(['+dp', '+math', 'greedy'], prefix='+')
        assert tags == ['dp', 'math']

    def test_no_match(self):
        tags = parse_tags(['dp', 'math'], prefix='+')
        assert tags == []

    def test_bantags(self):
        tags = parse_tags(['~dp', '~math', '+greedy'], prefix='~')
        assert tags == ['dp', 'math']


class TestParseRating:
    def test_found(self):
        assert parse_rating(['dp', '1500', 'math']) == 1500

    def test_not_found(self):
        assert parse_rating(['dp', 'math']) is None

    def test_default(self):
        assert parse_rating(['dp'], default_value=800) == 800


class TestFilterFlags:
    def test_basic(self):
        args = ['+practice', 'dp', '+virtual']
        params = ['+practice', '+virtual', '+contest']
        flags, rest = filter_flags(args, params)
        assert flags == [True, True, False]
        assert rest == ['dp']

    def test_no_flags(self):
        flags, rest = filter_flags(['dp', 'math'], ['+practice'])
        assert flags == [False]
        assert rest == ['dp', 'math']


class TestNegateFlags:
    def test_basic(self):
        assert negate_flags(True, False, True) == [False, True, False]

    def test_all_false(self):
        assert negate_flags(False, False) == [True, True]


class TestFixUrls:
    def test_protocol_relative(self):
        u = cf.User(
            handle='test',
            firstName=None,
            lastName=None,
            country=None,
            city=None,
            organization=None,
            contribution=0,
            rating=1500,
            maxRating=1500,
            lastOnlineTimeSeconds=0,
            registrationTimeSeconds=0,
            friendOfCount=0,
            titlePhoto='//example.com/photo.jpg',
        )
        fixed = fix_urls(u)
        assert fixed.titlePhoto == 'https://example.com/photo.jpg'

    def test_already_https(self):
        u = cf.User(
            handle='test',
            firstName=None,
            lastName=None,
            country=None,
            city=None,
            organization=None,
            contribution=0,
            rating=1500,
            maxRating=1500,
            lastOnlineTimeSeconds=0,
            registrationTimeSeconds=0,
            friendOfCount=0,
            titlePhoto='https://example.com/photo.jpg',
        )
        fixed = fix_urls(u)
        assert fixed.titlePhoto == 'https://example.com/photo.jpg'


class TestIsNonstandardContest:
    def _contest(self, name):
        return cf.Contest(
            id=1,
            name=name,
            startTimeSeconds=0,
            durationSeconds=7200,
            type='CF',
            phase='FINISHED',
            preparedBy=None,
        )

    def test_wild(self):
        assert is_nonstandard_contest(self._contest('April Fools Wild Round'))

    def test_normal(self):
        c = self._contest('Codeforces Round #800 (Div. 2)')
        assert is_nonstandard_contest(c) is False

    def test_kotlin(self):
        assert is_nonstandard_contest(self._contest('Kotlin Heroes'))

    def test_unrated(self):
        assert is_nonstandard_contest(self._contest('Unrated Round'))


class TestSubFilterParse:
    def test_tags(self):
        sf = SubFilter()
        rest = sf.parse(['+dp', '+math'])
        assert set(sf.tags) == {'dp', 'math'}
        assert rest == []

    def test_bantags(self):
        sf = SubFilter()
        rest = sf.parse(['~dp', '~math'])
        assert set(sf.bantags) == {'dp', 'math'}
        assert rest == []

    def test_type_contest(self):
        sf = SubFilter()
        sf.parse(['+contest'])
        assert 'CONTESTANT' in sf.types

    def test_type_virtual(self):
        sf = SubFilter()
        sf.parse(['+virtual'])
        assert 'VIRTUAL' in sf.types

    def test_type_practice(self):
        sf = SubFilter()
        sf.parse(['+practice'])
        assert 'PRACTICE' in sf.types

    def test_type_outof(self):
        sf = SubFilter()
        sf.parse(['+outof'])
        assert 'OUT_OF_COMPETITION' in sf.types

    def test_defaults_all_types(self):
        sf = SubFilter()
        sf.parse(['+dp'])
        assert len(sf.types) == 4

    def test_team(self):
        sf = SubFilter()
        sf.parse(['+team'])
        assert sf.team is True

    def test_contest_filter(self):
        sf = SubFilter()
        sf.parse(['c+round'])
        assert 'round' in sf.contests

    def test_index_filter(self):
        sf = SubFilter()
        sf.parse(['i+A'])
        assert 'A' in sf.indices

    def test_rating_range(self):
        sf = SubFilter()
        sf.parse(['r>=1200', 'r<=1800'])
        assert sf.rlo == 1200
        assert sf.rhi == 1800

    def test_date_range(self):
        sf = SubFilter()
        sf.parse(['d>=2020', 'd<2021'])
        assert sf.dlo > 0
        assert sf.dhi > sf.dlo

    def test_unrecognized_args(self):
        sf = SubFilter()
        rest = sf.parse(['unknown', '+dp'])
        assert 'unknown' in rest

    def test_empty_tag_raises(self):
        sf = SubFilter()
        with pytest.raises(ParamParseError):
            sf.parse(['+'])

    def test_empty_bantag_raises(self):
        sf = SubFilter()
        with pytest.raises(ParamParseError):
            sf.parse(['~'])

    def test_mixed(self):
        sf = SubFilter()
        rest = sf.parse(['+dp', '~greedy', '+contest', 'r>=1200', 'other'])
        assert sf.tags == ['dp']
        assert sf.bantags == ['greedy']
        assert 'CONTESTANT' in sf.types
        assert sf.rlo == 1200
        assert rest == ['other']


class TestSubFilterRatingChanges:
    def test_date_range_filtering(self, make_rating_change):
        sf = SubFilter()
        sf.dlo = 1000
        sf.dhi = 2000
        changes = [
            make_rating_change(ratingUpdateTimeSeconds=500),
            make_rating_change(ratingUpdateTimeSeconds=1500),
            make_rating_change(ratingUpdateTimeSeconds=2500),
        ]
        filtered = sf.filter_rating_changes(changes)
        assert len(filtered) == 1
        assert filtered[0].ratingUpdateTimeSeconds == 1500

    def test_all_in_range(self, make_rating_change):
        sf = SubFilter()
        sf.dlo = 0
        sf.dhi = 10**10
        changes = [
            make_rating_change(ratingUpdateTimeSeconds=100),
            make_rating_change(ratingUpdateTimeSeconds=200),
        ]
        filtered = sf.filter_rating_changes(changes)
        assert len(filtered) == 2

    def test_none_in_range(self, make_rating_change):
        sf = SubFilter()
        sf.dlo = 1000
        sf.dhi = 2000
        changes = [
            make_rating_change(ratingUpdateTimeSeconds=500),
            make_rating_change(ratingUpdateTimeSeconds=2500),
        ]
        filtered = sf.filter_rating_changes(changes)
        assert len(filtered) == 0


class TestLoadContestWriters:
    def test_a_missing_file_is_only_information(self, tmp_path, monkeypatch, caplog):
        # The file is optional: its absence never reaches the log channel.
        missing = tmp_path / 'contest_writers.json'
        monkeypatch.setattr(constants, 'CONTEST_WRITERS_JSON_FILE_PATH', str(missing))

        with caplog.at_level(logging.INFO):
            assert _load_contest_writers() is None

        assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
            (logging.INFO, 'JSON file containing contest writers not found')
        ]

    def test_the_file_gives_each_contest_s_writers(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / 'contest_writers.json'
        path.write_text(
            json.dumps([{'id': 2273, 'writers': ['Alice', 'bob']}]), encoding='utf-8'
        )
        monkeypatch.setattr(constants, 'CONTEST_WRITERS_JSON_FILE_PATH', str(path))

        with caplog.at_level(logging.INFO):
            assert _load_contest_writers() == {2273: ['alice', 'bob']}

        assert caplog.messages == ['Contest writers loaded from JSON file']

    def test_a_broken_file_raises_without_saying_it_loaded(
        self, tmp_path, monkeypatch, caplog
    ):
        path = tmp_path / 'contest_writers.json'
        path.write_text(json.dumps([{'id': 2273}]), encoding='utf-8')
        monkeypatch.setattr(constants, 'CONTEST_WRITERS_JSON_FILE_PATH', str(path))

        with caplog.at_level(logging.INFO), pytest.raises(KeyError):
            _load_contest_writers()

        assert caplog.messages == []


class TestSubmissionsFollowingRenames:
    """A handle kept since a challenge or duel was given is asked under the
    account's new handle once Codeforces no longer knows it.
    """

    @pytest.fixture
    def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        asked: list[str] = []
        current = {'NewName': ['a submission'], 'Same': ['hers']}

        async def status(*, handle: str) -> list[str]:
            asked.append(handle)
            if handle not in current:
                raise cf.HandleNotFoundError('handle: not found', handle)
            return current[handle]

        async def resolve_redirects(
            handles: list[str], skip_filter: bool = False
        ) -> dict[str, object]:
            assert skip_filter
            renames = {'OldName': 'NewName', 'Stuck': 'Stuck'}
            return {
                handle: SimpleNamespace(handle=renames[handle])
                for handle in handles
                if handle in renames
            }

        monkeypatch.setattr(cf.user, 'status', status)
        monkeypatch.setattr(cf, 'resolve_redirects', resolve_redirects)
        return asked

    async def test_a_handle_still_known_is_asked_once(self, asked: list[str]) -> None:
        assert await submissions_following_renames('Same') == ('Same', ['hers'])
        assert asked == ['Same']

    async def test_a_renamed_account_is_asked_under_its_new_handle(
        self, asked: list[str]
    ) -> None:
        assert await submissions_following_renames('OldName') == (
            'NewName',
            ['a submission'],
        )
        assert asked == ['OldName', 'NewName']

    @pytest.mark.parametrize('handle', ['Gone', 'Stuck'])
    async def test_a_handle_with_no_account_or_no_new_name_is_still_not_found(
        self, asked: list[str], handle: str
    ) -> None:
        with pytest.raises(cf.HandleNotFoundError):
            await submissions_following_renames(handle)
        assert asked == [handle]


class TestGetVisitedContests:
    async def test_the_handles_are_asked_about_one_after_another(self, monkeypatch):
        # All at once, ;vc's 25 handles queued 25 seconds before Codeforces:
        # its own later calls were then refused as waiting too long.
        asked = []
        in_flight = 0
        most = 0

        async def status(*, handle):
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await asyncio.sleep(0)
            asked.append(handle)
            in_flight -= 1
            return []

        monkeypatch.setattr(cf.user, 'status', status)
        monkeypatch.setattr(
            codeforces_common,
            'cf_cache',
            SimpleNamespace(problemset_cache=SimpleNamespace(problem_to_contests={})),
        )
        handles = [f'user{n}' for n in range(25)]

        assert await codeforces_common.get_visited_contests(handles) == set()
        assert asked == handles
        assert most == 1
