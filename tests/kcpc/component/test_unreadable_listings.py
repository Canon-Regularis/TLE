"""Acceptance tests: a contest or event that its site still lists, but that
can't be read, is never announced as cancelled; and an answer that can't be
read is recorded as a failed read, not raised.

The sites are local stand-ins; the clients, sources, syncs, database and
repos are real, and time is a FakeClock.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from tests.kcpc.unit.test_atcoder_contests import row, upcoming_page
from tests.kcpc.unit.test_clist import first_object, page as clist_page
from tests.kcpc.unit.test_luma import feed, vevent
from tle.kcpc.core.clock import FakeClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.http import HostPolicy, HttpClient
from tle.kcpc.features.contests.repo import ContestRepo, ContestStatus
from tle.kcpc.features.contests.sources import AtCoderSource, ClistSource
from tle.kcpc.features.contests.sync import ContestSource, ContestSync, SyncReport
from tle.kcpc.features.workshops.repo import EventRepo, EventStatus
from tle.kcpc.features.workshops.sync import EventSync
from tle.kcpc.platforms import clist, luma
from tle.kcpc.platforms.atcoder import contests as atcoder
from tle.kcpc.platforms.atcoder.contests import AtCoderContestsClient
from tle.kcpc.platforms.clist import ClistClient
from tle.kcpc.platforms.luma import LumaCalendarClient

SYNC_INTERVAL = timedelta(minutes=10)
# More syncs than even a shrunken list's patience: 6 misses over 50 minutes.
SYNCS = 12
CALENDAR = 'cal-ExampleClub001'
HTML = 'text/html; charset=utf-8'
JSON = 'application/json'
CALENDAR_TYPE = 'text/calendar; charset=utf-8'


class FakeSite:
    """A local stand-in for AtCoder, clist.by and Luma at once: it answers every
    request with the reply set by ``reply``."""

    def __init__(self) -> None:
        self._reply = (b'', HTML)
        app = web.Application()
        app.router.add_get('/{tail:.*}', self._handle)
        self._server = TestServer(app, host='127.0.0.1')

    def url(self, path: str) -> str:
        return str(self._server.make_url(path))

    def reply(self, body: bytes | str, content_type: str) -> None:
        self._reply = (body.encode() if isinstance(body, str) else body, content_type)

    async def start(self) -> None:
        await self._server.start_server()

    async def close(self) -> None:
        await self._server.close()

    async def _handle(self, request: web.Request) -> web.Response:
        body, content_type = self._reply
        return web.Response(body=body, headers={'Content-Type': content_type})


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeSite]:
    site = FakeSite()
    await site.start()
    monkeypatch.setattr(atcoder, 'CONTESTS_URL', site.url('/contests/'))
    monkeypatch.setattr(clist, 'API_URL', site.url('/api/v4/contest/'))
    monkeypatch.setattr(luma, 'ICS_URL', site.url('/ics/get'))
    yield site
    await site.close()


@pytest.fixture
async def http(clock: FakeClock) -> AsyncIterator[HttpClient]:
    # One attempt and no pacing, so that nothing waits on the fake clock.
    client = HttpClient(
        user_agent='KCPC-bot-tests',
        clock=clock,
        policies={'127.0.0.1': HostPolicy(max_attempts=1)},
    )
    yield client
    await client.close()


@pytest.fixture
def atcoder_source(http: HttpClient, clock: FakeClock) -> AtCoderSource:
    return AtCoderSource(AtCoderContestsClient(http), clock)


@pytest.fixture
def codechef(http: HttpClient) -> ClistSource:
    client = ClistClient(http, username='test-user', api_key='test-key')
    return ClistSource(
        client,
        name='codechef',
        platform='codechef',
        resource='codechef.com',
        complete=True,
    )


@pytest.fixture
def repo(db: Database) -> ContestRepo:
    return ContestRepo(db)


@pytest.fixture
def contest_sync(db: Database, repo: ContestRepo, clock: FakeClock) -> ContestSync:
    return ContestSync(db, repo, clock)


@pytest.fixture
def event_repo(db: Database) -> EventRepo:
    return EventRepo(db)


@pytest.fixture
def event_sync(
    db: Database, event_repo: EventRepo, http: HttpClient, clock: FakeClock
) -> EventSync:
    client = LumaCalendarClient(http, tz=ZoneInfo('Europe/London'))
    return EventSync(db, event_repo, client, clock)


async def sync_for_a_while(
    sync: ContestSync, source: ContestSource, clock: FakeClock
) -> list[SyncReport]:
    reports = []
    for _ in range(SYNCS):
        await clock.advance(SYNC_INTERVAL)
        reports.append(await sync.sync(source))
    return reports


async def contest_statuses(
    repo: ContestRepo, platform: str
) -> dict[str, ContestStatus]:
    statuses = {}
    for record in await repo.source_records(platform):
        contest = await repo.by_id(record.contest_id)
        assert contest is not None
        statuses[record.reported.external_id] = contest.status
    return statuses


class TestAListingThatCanNotBeReadIsNotACancellation:
    async def test_atcoder(
        self,
        site: FakeSite,
        atcoder_source: AtCoderSource,
        contest_sync: ContestSync,
        repo: ContestRepo,
        clock: FakeClock,
    ) -> None:
        site.reply(upcoming_page(row('abc478'), row('arc231')), HTML)
        assert (await contest_sync.sync(atcoder_source)).added == 2

        garbled = row('abc478', start='2026-10-03 21:00:00')  # no offset
        site.reply(upcoming_page(garbled, row('arc231')), HTML)
        reports = await sync_for_a_while(contest_sync, atcoder_source, clock)

        assert {(r.ok, r.cancelled) for r in reports} == {(True, 0)}
        assert await contest_statuses(repo, 'atcoder') == {
            'abc478': ContestStatus.SCHEDULED,
            'arc231': ContestStatus.SCHEDULED,
        }

    async def test_clist_by(
        self,
        site: FakeSite,
        codechef: ClistSource,
        contest_sync: ContestSync,
        repo: ContestRepo,
        clock: FakeClock,
    ) -> None:
        other = first_object(id=70900003, href='https://www.codechef.com/START211')
        site.reply(clist_page(first_object(), other), JSON)
        assert (await contest_sync.sync(codechef)).added == 2

        out_of_range = first_object(end='9999-12-31T23:30:00-01:00')
        site.reply(clist_page(out_of_range, other), JSON)
        reports = await sync_for_a_while(contest_sync, codechef, clock)

        assert {(r.ok, r.cancelled) for r in reports} == {(True, 0)}
        assert await contest_statuses(repo, 'codechef') == {
            'clist-70900001': ContestStatus.SCHEDULED,
            'clist-70900003': ContestStatus.SCHEDULED,
        }

    async def test_clist_by_with_a_name_that_is_not_unicode(
        self,
        site: FakeSite,
        codechef: ClistSource,
        contest_sync: ContestSync,
        repo: ContestRepo,
        clock: FakeClock,
    ) -> None:
        # JSON can escape a lone surrogate, which the database can't store.
        other = first_object(id=70900003, href='https://www.codechef.com/START211')
        site.reply(clist_page(first_object(), other), JSON)
        assert (await contest_sync.sync(codechef)).added == 2

        site.reply(clist_page(first_object(event='Starters \ud800'), other), JSON)
        reports = await sync_for_a_while(contest_sync, codechef, clock)

        assert {(r.ok, r.cancelled) for r in reports} == {(True, 0)}
        assert await contest_statuses(repo, 'codechef') == {
            'clist-70900001': ContestStatus.SCHEDULED,
            'clist-70900003': ContestStatus.SCHEDULED,
        }

    async def test_luma(
        self,
        site: FakeSite,
        event_sync: EventSync,
        event_repo: EventRepo,
        clock: FakeClock,
    ) -> None:
        uid, other = 'UID:evt-A@events.lu.ma', 'UID:evt-B@events.lu.ma'
        start = 'DTSTART:20261008T170000Z'
        site.reply(feed(vevent(uid, start), vevent(other, start)), CALENDAR_TYPE)
        assert (await event_sync.sync(CALENDAR)).added == 2

        site.reply(
            feed(vevent(uid, 'DTSTART:not-a-date'), vevent(other, start)),
            CALENDAR_TYPE,
        )
        reports = []
        for _ in range(SYNCS):
            await clock.advance(SYNC_INTERVAL)
            reports.append(await event_sync.sync(CALENDAR))

        assert {(r.ok, r.cancelled) for r in reports} == {(True, 0)}
        assert {
            event.luma_id: event.status for event in await event_repo.events(CALENDAR)
        } == {'evt-A': EventStatus.SCHEDULED, 'evt-B': EventStatus.SCHEDULED}


class TestAnAnswerThatCanNotBeReadIsAFailedRead:
    @pytest.mark.parametrize(
        ('body', 'content_type'),
        [
            ('<html><body>AtCoder is under maintenance.</body></html>', HTML),
            (upcoming_page(row(duration='-')), HTML),
            (upcoming_page(row()).encode('utf-16'), 'text/html; charset=base64'),
        ],
        ids=['not-the-contest-list', 'no-row-can-be-read', 'not-text'],
    )
    async def test_atcoder(
        self,
        site: FakeSite,
        atcoder_source: AtCoderSource,
        contest_sync: ContestSync,
        repo: ContestRepo,
        body: str | bytes,
        content_type: str,
    ) -> None:
        site.reply(body, content_type)

        report = await contest_sync.sync(atcoder_source)

        assert (report.ok, report.applied) == (False, False)
        assert report.error == "AtCoder's contest list could not be read."
        state = await repo.source_state('atcoder')
        assert state is not None and state.consecutive_failures == 1

    @pytest.mark.parametrize(
        'body',
        [
            b'[' * 100_000 + b']' * 100_000,
            clist_page(first_object(start='0001-01-01T00:30:00+01:00')),
        ],
        ids=['nested-too-deeply', 'only-a-time-out-of-range'],
    )
    async def test_clist_by(
        self,
        site: FakeSite,
        codechef: ClistSource,
        contest_sync: ContestSync,
        repo: ContestRepo,
        body: bytes,
        deep_json_overflows: None,
    ) -> None:
        site.reply(body, JSON)

        report = await contest_sync.sync(codechef)

        assert (report.ok, report.applied) == (False, False)
        assert report.error == "clist.by's contest list could not be read."
        state = await repo.source_state('codechef')
        assert state is not None and state.consecutive_failures == 1

    @pytest.mark.parametrize(
        'body',
        [
            b'BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:evt-A@events.lu.ma\n',
            b'<!DOCTYPE html>',
        ],
        ids=['truncated', 'html'],
    )
    async def test_luma(
        self,
        site: FakeSite,
        event_sync: EventSync,
        event_repo: EventRepo,
        body: bytes,
    ) -> None:
        site.reply(body, CALENDAR_TYPE)

        report = await event_sync.sync(CALENDAR)

        assert (report.ok, report.applied) == (False, False)
        assert report.error == "Luma's calendar feed could not be read."
        state = await event_repo.calendar_state(CALENDAR)
        assert state is not None and state.consecutive_failures == 1
