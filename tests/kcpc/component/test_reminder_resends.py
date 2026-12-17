"""End to end: what becomes of a reminder whose post may not have arrived.

The real ReminderEngine and DiscordPublisher, with the contests' and the
workshops' reminder sources, share one ResendChecks as bootstrap wires them.
They run on a migrated kcpc.db with a FakeClock, and post to FakeDiscord; the
contests come from a fake Codeforces source through ContestSync, and the
workshops from a fake Luma feed through EventSync.

In each scenario Discord times out on a reminder's send, so its claim stays
unconfirmed until the reconciler settles it: by finding the post, by sending
it again as it still reads, or by giving it up. Members must never get a post
twice, nor one that gives an old time, title or link.
"""

import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
import pytest

from tests.kcpc.discord_fakes import CHANNEL_ID, GUILD_ID, FakeDiscord, failing_send
from tle.kcpc.bot.publisher import DiscordPublisher, ReconcileReport
from tle.kcpc.core.clock import UTC, FakeClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.ledger import DeliveryLedger, DeliveryStatus
from tle.kcpc.core.publishing import ResendChecks
from tle.kcpc.core.reminders import ReminderEngine
from tle.kcpc.core.settings import FeatureRegistry, GuildSettingsRepo, default_registry
from tle.kcpc.core.timeutil import to_epoch
from tle.kcpc.features.contests.reminders import ContestReminders
from tle.kcpc.features.contests.repo import ContestInfo, ContestRepo
from tle.kcpc.features.contests.settings import CONTESTS, SPEC as CONTESTS_SPEC
from tle.kcpc.features.contests.sync import ContestSync, SourceSnapshot
from tle.kcpc.features.workshops.reminders import WorkshopReminders
from tle.kcpc.features.workshops.repo import EventRepo
from tle.kcpc.features.workshops.settings import SPEC as WORKSHOPS_SPEC, WORKSHOPS
from tle.kcpc.features.workshops.sync import EventSync
from tle.kcpc.platforms.luma import CalendarNotFound, LumaEvent, LumaFeed

LONDON = ZoneInfo('Europe/London')
CALENDAR = 'cal-ClubWorkshops01'
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)  # where the clock starts
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
ROUND = 2 * HOUR + 15 * MINUTE
# Past the publisher's stale_after (2 minutes), so a claim is reconciled.
STALE = 3 * MINUTE
# Due at once: the reminder an hour before is due from 60 minutes before.
START = NOW + 50 * MINUTE
LATER = START + 30 * MINUTE  # where a contest or workshop moves to

CLAIMED = DeliveryStatus.CLAIMED
SENT = DeliveryStatus.SENT
SKIPPED = DeliveryStatus.SKIPPED

DIV_1 = 'Codeforces Round 1050 (Div. 1)'
DIV_2 = 'Codeforces Round 1050 (Div. 2)'


def stamp(moment: datetime, style: str) -> str:
    return f'<t:{to_epoch(moment)}:{style}>'


def codeforces_round(
    contest_id: int,
    start: datetime = START,
    *,
    name: str = DIV_1,
    end: datetime | None = None,
    url: str | None = None,
) -> ContestInfo:
    return ContestInfo(
        platform='codeforces',
        external_id=str(contest_id),
        name=name,
        start=start,
        start_date=None,
        end=start + ROUND if end is None else end,
        url=f'https://codeforces.com/contests/{contest_id}' if url is None else url,
    )


def luma_event(
    luma_id: str, start: datetime = START, *, location: str = 'Bush House 3.01'
) -> LumaEvent:
    return LumaEvent(
        luma_id=luma_id,
        name=f'Workshop {luma_id}',
        start=start,
        end=start + 2 * HOUR,
        url=f'https://luma.com/{luma_id}',
        location=location,
    )


class FakeCodeforces:
    """A ContestSource listing whatever rounds it is given, in full."""

    name = platform = 'codeforces'

    def __init__(self) -> None:
        self._contests: list[ContestInfo] = []

    def serve(self, *contests: ContestInfo) -> None:
        self._contests = list(contests)

    async def fetch(self) -> SourceSnapshot:
        return SourceSnapshot(list(self._contests), complete=True)


class FakeFeed:
    """A Luma feed serving whatever events each calendar is given."""

    def __init__(self) -> None:
        self.events: dict[str, list[LumaEvent]] = {}

    def serve(self, calendar_id: str, events: Sequence[LumaEvent]) -> None:
        self.events[calendar_id] = list(events)

    async def fetch(self, calendar_id: str) -> LumaFeed:
        if calendar_id not in self.events:
            raise CalendarNotFound(calendar_id)
        return LumaFeed(tuple(self.events[calendar_id]))


class Bot:
    """KCPC's reminders as the bot runs them, posting to FakeDiscord.

    ``sync`` does what the sync jobs do, and ``tick`` what the reminders job
    does; ``tick_timing_out`` is a tick whose sends time out, leaving their
    claims unconfirmed. ``reconcile`` runs the reconcile job once the claims
    are stale.
    """

    def __init__(
        self,
        db: Database,
        clock: FakeClock,
        guild_settings: GuildSettingsRepo,
        ledger: DeliveryLedger,
    ) -> None:
        self.clock = clock
        self.ledger = ledger
        self.discord = FakeDiscord(clock)
        # One for all, as bootstrap wires them.
        checks = ResendChecks()
        self.publisher = DiscordPublisher(
            self.discord.bot, guild_settings, ledger, clock, checks=checks
        )
        self.engine = ReminderEngine(
            guild_settings, ledger, self.publisher, clock, checks=checks
        )
        contests = ContestRepo(db, tz=LONDON)
        self.codeforces = FakeCodeforces()
        self.contest_sync = ContestSync(db, contests, clock)
        self.contests = ContestReminders(contests)
        self.engine.register(self.contests)
        events = EventRepo(db)
        self.feed = FakeFeed()
        self.event_sync = EventSync(db, events, self.feed, clock)
        self.workshops = WorkshopReminders(events, None)
        self.engine.register(self.workshops)

    async def sync(self) -> None:
        await self.contest_sync.sync(self.codeforces)
        self.contests.mark_synced('codeforces')
        if CALENDAR in self.feed.events:
            await self.event_sync.sync(CALENDAR)
            self.workshops.mark_synced(CALENDAR)

    async def tick(self) -> None:
        await self.engine.tick()

    async def tick_timing_out(self, *, created: bool = False) -> None:
        """A tick whose sends time out, after Discord created the post if
        ``created``; then Discord works again.
        """
        channel = self.discord.channel
        channel.send.side_effect = failing_send(
            self.discord, asyncio.TimeoutError(), created=created
        )
        try:
            await self.engine.tick()
        finally:
            channel.send.side_effect = self.discord.post

    async def reconcile(self) -> ReconcileReport:
        await self.clock.advance(STALE)
        return await self.publisher.reconcile()

    async def run_until(self, when: datetime) -> None:
        """The reminders job, every minute until ``when``."""
        while self.clock.now() < when:
            await self.clock.advance(MINUTE)
            await self.engine.tick()

    def posts(self) -> list[str]:
        """The title of each post Discord has."""
        return [str(post.embeds[0].title) for post in self.discord.posts]

    def description(self, index: int = -1) -> str:
        return str(self.discord.posts[index].embeds[0].description)

    async def history(
        self, subject: str, subject_id: str
    ) -> list[tuple[str | None, DeliveryStatus, str | None, int | None]]:
        """Each delivery about it: (kind, status, reason, revision)."""
        found = await self.ledger.history_for(GUILD_ID, subject, [subject_id])
        return [
            (record.kind, record.status, record.reason, record.revision)
            for record in found.get(subject_id, [])
        ]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW, io_grace=0)


@pytest.fixture
def feature_registry() -> FeatureRegistry:
    registry = default_registry()
    registry.register(CONTESTS_SPEC, replace=True)
    registry.register(WORKSHOPS_SPEC, replace=True)
    return registry


@pytest.fixture
async def bot(
    db: Database,
    clock: FakeClock,
    guild_settings: GuildSettingsRepo,
    ledger: DeliveryLedger,
) -> Bot:
    return Bot(db, clock, guild_settings, ledger)


async def follow_contests(
    guild_settings: GuildSettingsRepo, **settings: object
) -> None:
    await guild_settings.update(
        GUILD_ID, CONTESTS, enabled=True, channel_id=CHANNEL_ID, **settings
    )


async def follow_workshops(guild_settings: GuildSettingsRepo) -> None:
    await guild_settings.update(
        GUILD_ID,
        WORKSHOPS,
        enabled=True,
        channel_id=CHANNEL_ID,
        calendar_id=CALENDAR,
        reminder_minutes=(60,),
    )


async def pending_reminder(bot: Bot, *rounds: ContestInfo) -> None:
    """The reminder of ``rounds`` (one round by default), claimed and left
    unconfirmed: Discord timed out before creating it.
    """
    bot.codeforces.serve(*(rounds or (codeforces_round(2051),)))
    await bot.sync()
    await bot.tick_timing_out()
    assert bot.posts() == []


class TestNothingChanged:
    async def test_a_reminder_that_never_arrived_is_sent_once(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)

        assert await bot.reconcile() == ReconcileReport(resent=1)
        await bot.run_until(START + 10 * MINUTE)
        assert await bot.reconcile() == ReconcileReport()

        assert bot.posts() == [f'Starting soon: {DIV_1}']
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SENT, None, 0)
        ]

    async def test_a_reminder_that_arrived_is_confirmed_and_not_sent_again(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        bot.codeforces.serve(codeforces_round(2051))
        await bot.sync()
        await bot.tick_timing_out(created=True)

        assert await bot.reconcile() == ReconcileReport(confirmed=1)
        await bot.run_until(START + 10 * MINUTE)

        assert bot.posts() == [f'Starting soon: {DIV_1}']


class TestMoved:
    async def test_a_contest_moved_gets_one_reminder_at_its_new_time(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        bot.codeforces.serve(codeforces_round(2051, LATER))
        await bot.sync()

        # Sent again, it would give the old time.
        assert await bot.reconcile() == ReconcileReport(lost=1)
        assert bot.posts() == []
        await bot.run_until(LATER + 10 * MINUTE)
        assert await bot.reconcile() == ReconcileReport()

        # Its reminder at the new time, and no notice of a change members
        # were never told the time it changed from.
        assert bot.posts() == [f'Starting soon: {DIV_1}']
        assert stamp(LATER, 'F') in bot.description()
        assert stamp(START, 'F') not in bot.description()
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'changed', 0),
            ('60m', SENT, None, 1),
        ]

    async def test_a_workshop_moved_gets_one_reminder_at_its_new_time(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_workshops(guild_settings)
        bot.feed.serve(CALENDAR, [luma_event('evt1')])
        await bot.sync()
        await bot.tick_timing_out()
        bot.feed.serve(CALENDAR, [luma_event('evt1', LATER)])
        await bot.sync()

        assert await bot.reconcile() == ReconcileReport(lost=1)
        assert bot.posts() == []
        await bot.run_until(LATER + 10 * MINUTE)
        assert await bot.reconcile() == ReconcileReport()

        assert bot.posts() == ['Starting soon: Workshop evt1']
        assert stamp(LATER, 'F') in bot.description()
        assert await bot.history('event', 'evt1') == [
            ('60m', SKIPPED, 'changed', 0),
            ('60m', SENT, None, 1),
        ]

    async def test_a_contest_moved_after_its_reminder_arrived_gets_a_notice(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        bot.codeforces.serve(codeforces_round(2051))
        await bot.sync()
        await bot.tick_timing_out(created=True)
        bot.codeforces.serve(codeforces_round(2051, LATER))
        await bot.sync()

        # It went out, so members were told the old time.
        assert await bot.reconcile() == ReconcileReport(confirmed=1)
        await bot.run_until(LATER + 10 * MINUTE)

        assert bot.posts() == [f'Starting soon: {DIV_1}', f'Time changed: {DIV_1}']
        assert f'**Previously:** {stamp(START, "F")}' in bot.description()


class TestNotices:
    async def moved_on_its_way(
        self, bot: Bot, guild_settings: GuildSettingsRepo, *, created: bool
    ) -> None:
        """A reminder that arrived, then a move whose notice timed out."""
        await follow_contests(guild_settings)
        bot.codeforces.serve(codeforces_round(2051))
        await bot.sync()
        await bot.tick()
        bot.codeforces.serve(codeforces_round(2051, LATER))
        await bot.sync()
        await bot.tick_timing_out(created=created)

    async def test_a_notice_that_never_arrived_is_sent_once(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await self.moved_on_its_way(bot, guild_settings, created=False)
        assert bot.posts() == [f'Starting soon: {DIV_1}']

        assert await bot.reconcile() == ReconcileReport(resent=1)
        await bot.run_until(LATER + 10 * MINUTE)

        assert bot.posts() == [f'Starting soon: {DIV_1}', f'Time changed: {DIV_1}']
        assert f'**Previously:** {stamp(START, "F")}' in bot.description()

    @pytest.mark.parametrize('created', [True, False])
    async def test_a_rename_while_a_notice_is_on_its_way_gives_one_notice(
        self, bot: Bot, guild_settings: GuildSettingsRepo, created: bool
    ) -> None:
        # Once, the rename's revision sent the same notice again at once.
        renamed = 'Codeforces Round 1050 (Div. 1, rated)'
        await self.moved_on_its_way(bot, guild_settings, created=created)
        bot.codeforces.serve(codeforces_round(2051, LATER, name=renamed))
        await bot.sync()
        await bot.tick()
        assert len(bot.posts()) == (2 if created else 1)

        await bot.reconcile()
        await bot.run_until(LATER + 10 * MINUTE)

        # It arrived, or it is given up and sent as the contest now reads.
        title = DIV_1 if created else renamed
        assert bot.posts() == [f'Starting soon: {DIV_1}', f'Time changed: {title}']
        assert await bot.reconcile() == ReconcileReport()


class TestShownTextChanged:
    @pytest.mark.parametrize(
        ('changes', 'shown'),
        [
            ({'name': 'Codeforces Round 1050 (Div. 1, rated)'}, 'rated'),
            ({'end': START + 3 * HOUR}, '**Duration:** 3h'),
            ({'url': 'https://codeforces.com/contest/2051'}, '/contest/2051'),
        ],
        ids=['title', 'end', 'link'],
    )
    async def test_a_reminder_goes_out_as_the_contest_now_reads(
        self,
        bot: Bot,
        guild_settings: GuildSettingsRepo,
        changes: dict[str, object],
        shown: str,
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        bot.codeforces.serve(codeforces_round(2051, **changes))  # type: ignore[arg-type]
        await bot.sync()

        assert await bot.reconcile() == ReconcileReport(lost=1)
        await bot.tick()
        await bot.run_until(START + 10 * MINUTE)

        (post,) = bot.discord.posts
        embed: discord.Embed = post.embeds[0]
        assert shown in f'{embed.title} {embed.description} {embed.url}'
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'changed', 0),
            ('60m', SENT, None, 1),
        ]

    async def test_a_workshop_whose_location_changed_goes_out_as_it_now_reads(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_workshops(guild_settings)
        bot.feed.serve(CALENDAR, [luma_event('evt1')])
        await bot.sync()
        await bot.tick_timing_out()
        bot.feed.serve(CALENDAR, [luma_event('evt1', location='Strand Building 2.01')])
        await bot.sync()

        assert await bot.reconcile() == ReconcileReport(lost=1)
        await bot.tick()

        assert bot.posts() == ['Starting soon: Workshop evt1']
        assert 'Strand Building 2.01' in bot.description()

    async def test_of_a_grouped_reminder_only_the_changed_contest_is_sent(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        # A known limit: the group is given up together, and the contest that
        # did not change has a record of its revision, so is not reminded of
        # again. Its reminder is lost rather than sent with old text.
        await follow_contests(guild_settings)
        await pending_reminder(
            bot, codeforces_round(2051), codeforces_round(2052, name=DIV_2)
        )
        renamed = 'Codeforces Round 1050 (Div. 2, rated)'
        bot.codeforces.serve(
            codeforces_round(2051), codeforces_round(2052, name=renamed)
        )
        await bot.sync()

        assert await bot.reconcile() == ReconcileReport(lost=1)
        await bot.run_until(START + 10 * MINUTE)

        assert bot.posts() == [f'Starting soon: {renamed}']
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'changed', 0)
        ]
        assert await bot.history('contest', 'codeforces:2052') == [
            ('60m', SKIPPED, 'changed', 0),
            ('60m', SENT, None, 1),
        ]


class TestNoLongerWanted:
    async def test_a_reminder_of_a_platform_no_longer_followed_is_given_up(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        await follow_contests(guild_settings, platforms=('atcoder',))

        assert await bot.reconcile() == ReconcileReport(lost=1)
        await bot.run_until(START + 10 * MINUTE)

        assert bot.posts() == []
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'platform-off', 0)
        ]

    async def test_a_reminder_of_a_feature_turned_off_is_given_up(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        await guild_settings.update(GUILD_ID, CONTESTS, enabled=False)

        assert await bot.reconcile() == ReconcileReport(lost=1)

        assert bot.posts() == []
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'disabled', 0)
        ]

    async def test_a_reminder_that_cannot_be_looked_for_waits_until_it_expires(
        self, bot: Bot, guild_settings: GuildSettingsRepo
    ) -> None:
        # Without Read Message History, Discord gives an empty history: never
        # proof that the post did not arrive.
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        bot.discord.channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, send_messages=True, embed_links=True
        )

        assert await bot.reconcile() == ReconcileReport(pending=1)
        await bot.run_until(START + 10 * MINUTE)
        assert await bot.reconcile() == ReconcileReport(lost=1)

        assert bot.posts() == []
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'expired', 0)
        ]

    async def test_a_reminder_that_expired_unsent_is_given_up(
        self, bot: Bot, guild_settings: GuildSettingsRepo, clock: FakeClock
    ) -> None:
        await follow_contests(guild_settings)
        await pending_reminder(bot)
        await clock.advance_to(START)

        assert await bot.reconcile() == ReconcileReport(lost=1)

        assert bot.posts() == []
        assert await bot.history('contest', 'codeforces:2051') == [
            ('60m', SKIPPED, 'lost', 0)
        ]
