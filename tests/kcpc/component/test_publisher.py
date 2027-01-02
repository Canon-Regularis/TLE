"""Tests for tle.kcpc.bot.publisher: posting through the ledger, and reconciling.

Discord is faked: ``FakeDiscord.post`` creates messages that the channel's
history then returns, so a test can make a send fail before or after Discord
created the message and check what the reconciler makes of it. The last tests
crash the bot mid-send and restart it on the same kcpc.db file.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from tests.kcpc.discord_fakes import (
    BOT_USER_ID,
    CHANNEL_ID,
    GUILD_ID,
    NEW_ROLE_ID,
    OTHER_CHANNEL_ID,
    OTHER_GUILD_ID,
    POST_PERMISSIONS,
    ROLE_ID,
    THREAD_POST_PERMISSIONS,
    FakeDiscord,
    failing_send,
    http_error,
)
from tle.kcpc.bot.embeds import find_batch_marker, to_embed
from tle.kcpc.bot.publisher import (
    DiscordPublisher,
    ReconcileReport,
    can_ping_role,
    missing_post_permissions,
)
from tle.kcpc.core.clock import FakeClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.ledger import (
    Delivery,
    DeliveryLedger,
    DeliveryRecord,
    DeliveryStatus,
    marker_for,
)
from tle.kcpc.core.messages import OutgoingMessage
from tle.kcpc.core.migrations import open_database
from tle.kcpc.core.publishing import (
    RESEND,
    PublishOutcome,
    PublishResult,
    ResendChecks,
    ResendDecision,
    always_resend,
    give_up,
    wait,
)
from tle.kcpc.core.settings import FeatureSettings, GuildSettingsRepo, default_registry

CLAIMED = DeliveryStatus.CLAIMED
SENT = DeliveryStatus.SENT
SKIPPED = DeliveryStatus.SKIPPED

FEATURE = 'workshops'
KEY = 'remind:1:event:graphs:60:r0'
OTHER_KEY = 'remind:1:event:trees:60:r0'
PUBLISHER_LOGGER = 'tle.kcpc.bot.publisher'

STALE_AFTER = timedelta(minutes=2)  # the publisher's default
STALE = STALE_AFTER + timedelta(minutes=1)

MESSAGE = OutgoingMessage(
    title='Graphs 101 starts in 1 hour',
    content='See you there!',
    footer='KCPC workshops',
)


@pytest.fixture
def fake(clock: FakeClock) -> FakeDiscord:
    return FakeDiscord(clock)


class ScriptedCheck:
    """A feature's resend check that answers ``decision``, and records what it
    is asked: each batch's keys, and the settings it is given.
    """

    def __init__(self) -> None:
        self.decision: ResendDecision = RESEND
        self.calls: list[tuple[list[str], FeatureSettings]] = []

    async def __call__(
        self, records: Sequence[DeliveryRecord], settings: FeatureSettings
    ) -> ResendDecision:
        self.calls.append(([record.key for record in records], settings))
        return self.decision


@pytest.fixture
def check() -> ScriptedCheck:
    return ScriptedCheck()


@pytest.fixture
def checks(check: ScriptedCheck) -> ResendChecks:
    """The resend checks, with ``check`` for the workshops' reminders."""
    made = ResendChecks()
    made.register(FEATURE, 'remind', check)
    return made


@pytest.fixture
async def publisher(
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    ledger: DeliveryLedger,
    clock: FakeClock,
    checks: ResendChecks,
) -> DiscordPublisher:
    """A publisher for a guild that posts workshops in the channel, with a role."""
    await guild_settings.update(
        GUILD_ID, FEATURE, enabled=True, channel_id=CHANNEL_ID, role_id=ROLE_ID
    )
    return DiscordPublisher(fake.bot, guild_settings, ledger, clock, checks=checks)


def delivery(
    key: str = KEY,
    *,
    guild_id: int = GUILD_ID,
    feature: str = FEATURE,
    expires_at: datetime | None = None,
) -> Delivery:
    return Delivery(key=key, guild_id=guild_id, feature=feature, expires_at=expires_at)


async def record(ledger: DeliveryLedger, key: str = KEY) -> DeliveryRecord:
    found = await ledger.get(key)
    assert found is not None
    return found


async def ledger_is_empty(ledger: DeliveryLedger) -> bool:
    return await ledger.status_counts() == {CLAIMED: 0, SENT: 0, SKIPPED: 0}


def sent_kwargs(channel: MagicMock) -> dict[str, Any]:
    """The arguments of the channel's latest send."""
    assert channel.send.await_args is not None
    kwargs: dict[str, Any] = channel.send.await_args.kwargs
    return kwargs


def logged(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == PUBLISHER_LOGGER and record.levelno == level
    ]


async def publish_pending(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    item: Delivery,
    *,
    created: bool,
    error: BaseException | None = None,
) -> None:
    """Publish ``item`` with a send that fails with ``error`` (a timeout by
    default), after Discord created the message or before; then Discord works
    again."""
    error = asyncio.TimeoutError() if error is None else error
    fake.channel.send.side_effect = failing_send(fake, error, created=created)
    result = await publisher.publish([item], MESSAGE)
    assert result.outcome is PublishOutcome.PENDING
    fake.channel.send.side_effect = fake.post


@pytest.mark.parametrize(
    ('changes', 'reason'),
    [({'enabled': False}, 'disabled'), ({'channel_id': None}, 'no-channel')],
)
async def test_nothing_is_posted_for_an_unconfigured_feature(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    ledger: DeliveryLedger,
    changes: dict[str, Any],
    reason: str,
) -> None:
    await guild_settings.update(GUILD_ID, FEATURE, **changes)

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(PublishOutcome.NOT_CONFIGURED, reason=reason)
    fake.channel.send.assert_not_awaited()
    assert await ledger_is_empty(ledger)


def allow_list(fake: FakeDiscord, *listed: int) -> None:
    """ALLOWED_GUILD_IDS lists only the guilds ``listed``, as the bot's access
    service, which KCPC reaches as ``bot.access``, says.
    """
    fake.bot.access = SimpleNamespace(guild_allowed=lambda guild_id: guild_id in listed)


@pytest.mark.parametrize('listed', [False, True], ids=['unlisted', 'listed'])
async def test_nothing_is_posted_in_a_guild_the_allow_list_leaves_out(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    listed: bool,
) -> None:
    allow_list(fake, *([GUILD_ID] if listed else [OTHER_GUILD_ID]))

    result = await publisher.publish([delivery()], MESSAGE)

    if listed:
        assert result.outcome is PublishOutcome.SENT
        fake.channel.send.assert_awaited_once()
    else:
        # As for a feature turned off: nothing recorded, its settings kept.
        assert result == PublishResult(PublishOutcome.NOT_CONFIGURED, reason='unlisted')
        fake.channel.send.assert_not_awaited()
        assert await ledger_is_empty(ledger)


@pytest.mark.parametrize('enabled', [True, False], ids=['configured', 'disabled'])
async def test_publishing_inside_a_transaction_is_refused(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    ledger: DeliveryLedger,
    db: Database,
    enabled: bool,
) -> None:
    # The claim would not be committed before the send, so a rollback (or a
    # crash mid-send) would forget a post that went out. Refused even while
    # the feature is off, so the mistake shows before the feature is set up.
    await guild_settings.update(GUILD_ID, FEATURE, enabled=enabled)

    with pytest.raises(RuntimeError, match='outside any database transaction'):
        async with db.transaction():
            await publisher.publish([delivery()], MESSAGE)

    fake.channel.send.assert_not_awaited()
    assert await ledger_is_empty(ledger)
    expected = PublishOutcome.SENT if enabled else PublishOutcome.NOT_CONFIGURED
    assert (await publisher.publish([delivery()], MESSAGE)).outcome is expected


def delete_channel(fake: FakeDiscord) -> None:
    del fake.channels[CHANNEL_ID]


def replace_with_a_category(fake: FakeDiscord) -> None:
    fake.channels[CHANNEL_ID] = MagicMock(
        spec=discord.CategoryChannel, id=CHANNEL_ID, guild=fake.guild
    )


def move_to_another_guild(fake: FakeDiscord) -> None:
    fake.channel.guild = MagicMock(spec=discord.Guild, id=OTHER_GUILD_ID)


@pytest.mark.parametrize(
    'lose_channel', [delete_channel, replace_with_a_category, move_to_another_guild]
)
async def test_a_missing_channel_is_undeliverable_and_alerted_once(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
    lose_channel: Callable[[FakeDiscord], None],
) -> None:
    lose_channel(fake)

    first = await publisher.publish([delivery()], MESSAGE)
    second = await publisher.publish([delivery()], MESSAGE)

    expected = PublishResult(PublishOutcome.UNDELIVERABLE, reason='channel-missing')
    assert first == second == expected
    fake.channel.send.assert_not_awaited()
    assert await ledger_is_empty(ledger)
    (warning,) = logged(caplog, logging.WARNING)
    assert f"can't post workshops messages in channel {CHANNEL_ID}" in warning
    assert '(channel-missing)' in warning


async def test_a_post_waits_while_its_guild_is_unavailable(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Just after the bot reconnects, a guild's channels are unknown until
    # Discord sends the guild: that is no reason to alert admins.
    delete_channel(fake)
    fake.guild.unavailable = True

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(
        PublishOutcome.UNDELIVERABLE, reason='guild-unavailable'
    )
    fake.channel.send.assert_not_awaited()
    assert await ledger_is_empty(ledger)
    assert logged(caplog, logging.WARNING) == []


async def test_missing_permissions_are_undeliverable_and_alerted_once(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake.channel.permissions_for.return_value = discord.Permissions(
        view_channel=True, send_messages=True
    )

    first = await publisher.publish([delivery()], MESSAGE)
    second = await publisher.publish([delivery()], MESSAGE)

    reason = 'missing-permissions: embed_links, read_message_history'
    assert first == second == PublishResult(PublishOutcome.UNDELIVERABLE, reason=reason)
    fake.channel.permissions_for.assert_called_with(fake.guild.me)
    fake.channel.send.assert_not_awaited()
    assert await ledger_is_empty(ledger)
    (warning,) = logged(caplog, logging.WARNING)
    assert reason in warning


async def test_an_alert_is_repeated_after_the_alert_interval(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=PUBLISHER_LOGGER)
    delete_channel(fake)

    await publisher.publish([delivery()], MESSAGE)
    await clock.advance(timedelta(hours=23, minutes=59))
    await publisher.publish([delivery()], MESSAGE)

    assert len(logged(caplog, logging.WARNING)) == 1
    assert len(logged(caplog, logging.INFO)) == 1  # the repeat stays in the log file

    await clock.advance(timedelta(minutes=1))
    await publisher.publish([delivery()], MESSAGE)

    assert len(logged(caplog, logging.WARNING)) == 2


async def test_a_post_is_sent_once(
    publisher: DiscordPublisher, fake: FakeDiscord, ledger: DeliveryLedger
) -> None:
    result = await publisher.publish([delivery()], MESSAGE)

    (post,) = fake.posts
    assert result == PublishResult(PublishOutcome.SENT, message_id=post.id, keys=(KEY,))
    (embed,) = post.embeds
    assert embed.title == 'Graphs 101 starts in 1 hour'
    assert embed.footer.text == f'KCPC workshops · ref {marker_for(KEY)}'
    row = await record(ledger)
    assert (row.status, row.channel_id, row.message_id) == (SENT, CHANNEL_ID, post.id)

    again = await publisher.publish([delivery()], MESSAGE)

    assert again == PublishResult(PublishOutcome.ALREADY_HANDLED)
    assert len(fake.posts) == 1


async def test_a_group_with_a_known_key_is_sent_for_the_new_keys_only(
    publisher: DiscordPublisher, fake: FakeDiscord, ledger: DeliveryLedger
) -> None:
    await publisher.publish([delivery(KEY)], MESSAGE)

    result = await publisher.publish([delivery(KEY), delivery(OTHER_KEY)], MESSAGE)

    first, second = fake.posts
    assert result.outcome is PublishOutcome.SENT
    assert result.keys == (OTHER_KEY,)
    assert find_batch_marker(second) == marker_for(OTHER_KEY)
    assert (await record(ledger, KEY)).message_id == first.id
    assert (await record(ledger, OTHER_KEY)).message_id == second.id
    assert (
        await publisher.publish([delivery(KEY), delivery(OTHER_KEY)], MESSAGE)
    ).outcome is PublishOutcome.ALREADY_HANDLED


async def test_the_post_mentions_the_features_role_and_nobody_else(
    publisher: DiscordPublisher, fake: FakeDiscord
) -> None:
    await publisher.publish([delivery()], MESSAGE)

    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] == f'<@&{ROLE_ID}> See you there!'
    mentions = kwargs['allowed_mentions']
    assert (mentions.everyone, mentions.users, mentions.roles) == (
        False,
        False,
        [fake.role],
    )


async def test_a_message_without_text_is_just_the_mention(
    publisher: DiscordPublisher, fake: FakeDiscord
) -> None:
    await publisher.publish([delivery()], OutgoingMessage(title='Graphs 101'))

    assert sent_kwargs(fake.channel)['content'] == f'<@&{ROLE_ID}>'


async def test_a_message_can_opt_out_of_the_mention(
    publisher: DiscordPublisher, fake: FakeDiscord
) -> None:
    message = OutgoingMessage(title='Results', content='Well done!', mention_role=False)

    await publisher.publish([delivery()], message)

    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] == 'Well done!'
    assert kwargs['allowed_mentions'].roles is False
    fake.guild.get_role.assert_not_called()


async def test_a_feature_without_a_role_posts_without_a_mention(
    publisher: DiscordPublisher, fake: FakeDiscord, guild_settings: GuildSettingsRepo
) -> None:
    await guild_settings.update(GUILD_ID, FEATURE, role_id=None)

    await publisher.publish([delivery()], OutgoingMessage(title='Graphs 101'))

    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] is None
    assert kwargs['allowed_mentions'].roles is False


async def test_a_missing_role_is_alerted_and_the_post_goes_out_without_it(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await guild_settings.update(GUILD_ID, FEATURE, role_id=ROLE_ID + 1)

    result = await publisher.publish([delivery()], MESSAGE)

    assert result.outcome is PublishOutcome.SENT
    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] == 'See you there!'
    assert kwargs['allowed_mentions'].roles is False
    (warning,) = logged(caplog, logging.WARNING)
    assert f'role {ROLE_ID + 1} no longer exists in guild {GUILD_ID}' in warning


async def test_a_role_discord_would_not_notify_is_alerted_and_still_mentioned(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Not mentionable, and the bot lacks Mention Everyone in the channel (a
    # channel overwrite can deny it even where the server grants it).
    fake.role.mentionable = False

    result = await publisher.publish([delivery()], MESSAGE)
    await publisher.publish([delivery(OTHER_KEY)], MESSAGE)

    assert result.outcome is PublishOutcome.SENT
    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] == f'<@&{ROLE_ID}> See you there!'
    assert kwargs['allowed_mentions'].roles == [fake.role]
    (warning,) = logged(caplog, logging.WARNING)  # the second post is not alerted
    assert f'mention role {ROLE_ID}, but Discord notifies nobody' in warning


async def test_a_role_the_bot_may_ping_in_the_channel_is_not_alerted(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake.role.mentionable = False
    fake.channel.permissions_for.return_value = POST_PERMISSIONS | discord.Permissions(
        mention_everyone=True
    )

    assert (await publisher.publish([delivery()], MESSAGE)).outcome is (
        PublishOutcome.SENT
    )

    assert logged(caplog, logging.WARNING) == []
    fake.channel.permissions_for.assert_called_with(fake.guild.me)


@pytest.mark.parametrize(
    ('mentionable', 'mention_everyone', 'pingable'),
    [(True, False, True), (False, True, True), (False, False, False)],
)
def test_can_ping_role(
    fake: FakeDiscord, mentionable: bool, mention_everyone: bool, pingable: bool
) -> None:
    role = fake.add_role(NEW_ROLE_ID, mentionable=mentionable)
    permissions = discord.Permissions(mention_everyone=mention_everyone)
    channel = fake.add_channel(
        discord.TextChannel, OTHER_CHANNEL_ID, permissions=permissions
    )

    assert can_ping_role(channel, role) is pingable


@pytest.mark.parametrize(
    ('error', 'reason'),
    [
        (http_error(discord.Forbidden, 403, 'Missing Permissions'), 'discord-403'),
        (http_error(discord.NotFound, 404, 'Unknown Channel'), 'discord-404'),
    ],
)
async def test_a_post_discord_refuses_is_skipped_and_alerted(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
    error: discord.HTTPException,
    reason: str,
) -> None:
    fake.channel.send.side_effect = error

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(PublishOutcome.SKIPPED, reason=reason, keys=(KEY,))
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, reason)
    (warning,) = logged(caplog, logging.WARNING)
    assert str(error) in warning


async def test_a_post_discord_rejects_as_invalid_is_skipped_and_logged_as_a_bug(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake.channel.send.side_effect = http_error(
        discord.HTTPException, 400, {'code': 50035, 'message': 'Invalid Form Body'}
    )

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(
        PublishOutcome.SKIPPED, reason='rejected-400', keys=(KEY,)
    )
    assert (await record(ledger)).reason == 'rejected-400'
    (error,) = logged(caplog, logging.ERROR)
    assert 'Invalid Form Body' in error


@pytest.mark.parametrize(
    ('error', 'reason'),
    [
        (http_error(discord.DiscordServerError, 500), 'discord-500'),
        (http_error(discord.DiscordServerError, 503), 'discord-503'),
        # Discord only asked us to slow down, so the post can go out later.
        (http_error(discord.HTTPException, 429), 'discord-429'),
        (asyncio.TimeoutError(), 'timeout'),
        (aiohttp.ServerTimeoutError(), 'timeout'),
        (aiohttp.ServerDisconnectedError(), 'network'),
        (ConnectionResetError(10054, 'Connection reset by peer'), 'network'),
    ],
)
async def test_a_post_with_an_unknown_outcome_stays_claimed(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reason: str,
) -> None:
    fake.channel.send.side_effect = error

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(PublishOutcome.PENDING, reason=reason, keys=(KEY,))
    assert (await record(ledger)).status is CLAIMED
    (warning,) = logged(caplog, logging.WARNING)
    assert 'The reconciler will check whether it arrived' in warning


async def test_a_post_that_cannot_be_built_frees_the_claim_and_propagates(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A bug stopped the post before anything reached Discord, so nothing is
    # lost by letting the deliveries be claimed again.
    with monkeypatch.context() as patched:
        patched.setattr(
            'tle.kcpc.bot.publisher.to_embed',
            MagicMock(side_effect=RuntimeError('bug')),
        )
        with pytest.raises(RuntimeError, match='bug'):
            await publisher.publish([delivery()], MESSAGE)

    assert await ledger.get(KEY) is None
    fake.channel.send.assert_not_awaited()
    assert (await publisher.publish([delivery()], MESSAGE)).outcome is (
        PublishOutcome.SENT
    )


@pytest.mark.parametrize(
    'error',
    [
        # What discord.py raises when it can't read the answer to a send that
        # Discord accepted: a body without 'type', one decoded as text, one
        # that isn't JSON; and any other bug inside the send.
        KeyError('type'),
        TypeError('string indices must be integers'),
        ValueError('Expecting value: line 1 column 1 (char 0)'),
        RuntimeError('bug'),
    ],
)
@pytest.mark.parametrize(
    ('created', 'report'),
    [(True, ReconcileReport(confirmed=1)), (False, ReconcileReport(resent=1))],
    ids=['created', 'not created'],
)
async def test_an_unexpected_error_from_the_send_is_left_to_the_reconciler(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    created: bool,
    report: ReconcileReport,
) -> None:
    fake.channel.send.side_effect = failing_send(fake, error, created=created)

    result = await publisher.publish([delivery()], MESSAGE)

    assert result == PublishResult(
        PublishOutcome.PENDING, reason='unexpected-error', keys=(KEY,)
    )
    assert (await record(ledger)).status is CLAIMED
    (logged_error,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert 'The reconciler will check whether it arrived' in logged_error.getMessage()
    assert logged_error.exc_info is not None and logged_error.exc_info[1] is error
    # The post may well be out, so it is never sent again by the next publish,
    posts = len(fake.posts)
    again = await publisher.publish([delivery()], MESSAGE)
    assert again == PublishResult(PublishOutcome.ALREADY_HANDLED)
    assert len(fake.posts) == posts
    # and the reconciler confirms it, or sends it if it never arrived.
    fake.channel.send.side_effect = fake.post
    await clock.advance(STALE)
    assert await publisher.reconcile() == report
    (post,) = fake.posts
    assert (await record(ledger)).message_id == post.id


async def test_an_unexpected_error_from_a_resend_is_left_to_the_next_run(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.channel.send.side_effect = failing_send(fake, KeyError('type'), created=True)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(pending=1)

    assert (await record(ledger)).status is CLAIMED
    fake.channel.send.side_effect = fake.post
    assert await publisher.reconcile() == ReconcileReport(confirmed=1)
    (post,) = fake.posts
    assert (await record(ledger)).message_id == post.id


async def test_a_failed_confirm_leaves_a_sent_post_to_the_reconciler(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    confirm = ledger.confirm
    failures = [sqlite3.OperationalError('database is locked')]

    async def confirm_failing_once(batch: str, message_id: int) -> int:
        if failures:
            raise failures.pop()
        return await confirm(batch, message_id)

    monkeypatch.setattr(ledger, 'confirm', confirm_failing_once)

    with pytest.raises(sqlite3.OperationalError):
        await publisher.publish([delivery()], MESSAGE)

    # The post went out, so its claim must stand: freeing it would let the
    # next publish send it again.
    (post,) = fake.posts
    assert (await record(ledger)).status is CLAIMED
    again = await publisher.publish([delivery()], MESSAGE)
    assert again.outcome is PublishOutcome.ALREADY_HANDLED
    fake.channel.send.assert_awaited_once()
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(confirmed=1)
    assert (await record(ledger)).message_id == post.id
    assert len(fake.posts) == 1


async def test_a_cancelled_send_is_left_to_the_reconciler(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    started = asyncio.Event()

    async def hang(**kwargs: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    fake.channel.send.side_effect = hang
    task = asyncio.create_task(publisher.publish([delivery()], MESSAGE))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert (await record(ledger)).status is CLAIMED
    fake.channel.send.side_effect = fake.post
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(resent=1)


@pytest.mark.parametrize(
    'deliveries',
    [
        [],
        [delivery(KEY), delivery(OTHER_KEY, guild_id=OTHER_GUILD_ID)],
        [delivery(KEY), delivery(OTHER_KEY, feature='contests')],
    ],
    ids=['none', 'two guilds', 'two features'],
)
async def test_a_post_is_for_one_guild_and_feature(
    publisher: DiscordPublisher, fake: FakeDiscord, deliveries: list[Delivery]
) -> None:
    with pytest.raises(ValueError, match='exactly one guild and feature'):
        await publisher.publish(deliveries, MESSAGE)

    fake.channel.send.assert_not_awaited()


@pytest.mark.parametrize(
    ('kind', 'permissions'),
    [
        (discord.Thread, THREAD_POST_PERMISSIONS),
        (discord.VoiceChannel, POST_PERMISSIONS),
    ],
)
async def test_posts_can_go_to_threads_and_voice_channel_chats(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    kind: type[discord.abc.Messageable],
    permissions: discord.Permissions,
) -> None:
    channel = fake.add_channel(kind, OTHER_CHANNEL_ID, permissions=permissions)
    await guild_settings.update(GUILD_ID, FEATURE, channel_id=OTHER_CHANNEL_ID)

    result = await publisher.publish([delivery()], MESSAGE)

    assert result.outcome is PublishOutcome.SENT
    channel.send.assert_awaited_once()


@pytest.mark.parametrize(
    ('kind', 'permissions', 'missing'),
    [
        (discord.TextChannel, POST_PERMISSIONS, []),
        (discord.TextChannel, THREAD_POST_PERMISSIONS, ['send_messages']),
        (discord.Thread, THREAD_POST_PERMISSIONS, []),
        (discord.Thread, POST_PERMISSIONS, ['send_messages_in_threads']),
        (
            discord.VoiceChannel,
            discord.Permissions.none(),
            ['view_channel', 'send_messages', 'embed_links', 'read_message_history'],
        ),
    ],
)
def test_missing_post_permissions(
    fake: FakeDiscord,
    kind: type[discord.abc.Messageable],
    permissions: discord.Permissions,
    missing: list[str],
) -> None:
    channel = fake.add_channel(kind, OTHER_CHANNEL_ID, permissions=permissions)

    assert missing_post_permissions(channel) == missing


@pytest.mark.parametrize(
    ('kind', 'permissions', 'can'),
    [
        (discord.TextChannel, POST_PERMISSIONS, True),
        (discord.Thread, THREAD_POST_PERMISSIONS, True),
        (discord.VoiceChannel, POST_PERMISSIONS, True),
        (discord.TextChannel, THREAD_POST_PERMISSIONS, False),
        (discord.TextChannel, discord.Permissions(view_channel=True), False),
        (discord.StageChannel, POST_PERMISSIONS, False),  # takes no posts
    ],
)
def test_can_post_checks_the_channel_as_publish_does(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    kind: type[discord.abc.Messageable],
    permissions: discord.Permissions,
    can: bool,
) -> None:
    fake.add_channel(kind, OTHER_CHANNEL_ID, permissions=permissions)

    assert publisher.can_post(GUILD_ID, OTHER_CHANNEL_ID) is can


def test_can_post_is_false_for_a_channel_gone_or_in_another_guild(
    publisher: DiscordPublisher,
) -> None:
    assert publisher.can_post(GUILD_ID, CHANNEL_ID)
    assert not publisher.can_post(GUILD_ID, OTHER_CHANNEL_ID)  # no such channel
    assert not publisher.can_post(OTHER_GUILD_ID, CHANNEL_ID)


async def test_reconcile_confirms_a_post_that_arrived(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=True)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    (post,) = fake.posts
    row = await record(ledger)
    assert (row.status, row.message_id) == (SENT, post.id)
    assert fake.channel.send.await_count == 1


async def test_reconcile_searches_everything_since_shortly_before_the_claim(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    claimed_at = clock.now()
    await publish_pending(publisher, fake, delivery(), created=True)
    await clock.advance(STALE)

    await publisher.reconcile()

    kwargs = fake.channel.history.call_args.kwargs
    # Newest first, from 5 minutes before the claim (in case the bot's clock
    # runs ahead of Discord's), up to 1000 messages.
    assert kwargs['oldest_first'] is False
    assert kwargs['limit'] == 1000
    expected_after = discord.utils.time_snowflake(claimed_at - timedelta(minutes=5))
    assert kwargs['after'].id == expected_after


async def test_reconcile_finds_a_resend_long_after_the_claim(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    await fake.chatter(60)
    await clock.advance(timedelta(hours=3))  # the bot was away meanwhile
    # The resend reaches Discord, but its answer doesn't reach the bot.
    fake.channel.send.side_effect = failing_send(
        fake, asyncio.TimeoutError(), created=True
    )
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    fake.channel.send.side_effect = fake.post
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    (post,) = [post for post in fake.posts if post.author.id == BOT_USER_ID]
    assert (await record(ledger)).message_id == post.id


async def test_reconcile_finds_a_post_after_a_burst_of_chat_before_the_claim(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await fake.chatter(60)
    await clock.advance(timedelta(seconds=55))  # the burst came just before
    await publish_pending(
        publisher,
        fake,
        delivery(),
        created=True,
        error=http_error(discord.DiscordServerError, 503),
    )
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    (post,) = [post for post in fake.posts if post.author.id == BOT_USER_ID]
    assert (await record(ledger)).message_id == post.id


async def test_reconcile_skips_a_post_it_cannot_search_for_in_full(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Too many messages since the claim to read them all, so the post could be
    # among those not read: sending it again could post it twice.
    await publish_pending(publisher, fake, delivery(), created=False)
    await fake.chatter(1000)
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(skipped=1)

    fake.channel.send.assert_awaited_once()  # the first, failed, send
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'history-too-long')
    (warning,) = logged(caplog, logging.WARNING)
    assert 'rather than risk posting it twice' in warning


async def test_reconcile_resends_once_it_has_read_every_message_since_the_claim(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    await fake.chatter(999)  # one fewer than the most it reads
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)


async def test_every_send_of_a_batch_carries_its_own_nonce(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    # Discord answers a repeated nonce with the message it already created, so
    # a resend that repeats a post Discord did create can't post it twice.
    await publish_pending(publisher, fake, delivery(), created=False)
    nonce = sent_kwargs(fake.channel)['nonce']
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)
    assert sent_kwargs(fake.channel)['nonce'] == nonce

    await publisher.publish([delivery(OTHER_KEY)], MESSAGE)
    assert sent_kwargs(fake.channel)['nonce'] != nonce
    assert isinstance(nonce, str) and len(nonce) <= 25  # Discord's limit


async def test_reconcile_resends_a_post_that_never_arrived_once(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    reminder = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, reminder, created=False)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)

    (post,) = fake.posts
    assert find_batch_marker(post) == marker_for(KEY)
    row = await record(ledger)
    assert (row.status, row.message_id) == (SENT, post.id)
    # The reminder is never sent twice: nothing is left to reconcile, and
    # publishing it again is a no-op.
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport()
    assert (await publisher.publish([reminder], MESSAGE)).outcome is (
        PublishOutcome.ALREADY_HANDLED
    )
    assert len(fake.posts) == 1


async def test_reconcile_resends_with_the_features_current_role(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    new_role = fake.add_role(NEW_ROLE_ID)
    await guild_settings.update(GUILD_ID, FEATURE, role_id=NEW_ROLE_ID)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)

    kwargs = sent_kwargs(fake.channel)
    assert kwargs['content'] == f'<@&{NEW_ROLE_ID}> See you there!'
    assert kwargs['allowed_mentions'].roles == [new_role]


async def test_reconcile_alerts_a_resend_whose_role_discord_would_not_notify(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await publish_pending(
        publisher,
        fake,
        delivery(),
        created=False,
        error=http_error(discord.DiscordServerError, 500),
    )
    fake.role.mentionable = False  # a moderator turned it off meanwhile
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(resent=1)

    (warning,) = logged(caplog, logging.WARNING)
    assert f'mention role {ROLE_ID}, but Discord notifies nobody' in warning


async def test_reconcile_ignores_the_marker_in_someone_elses_message(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    # Someone else's message quoting the post's embed, marker and all.
    await fake.post(
        embed=to_embed(MESSAGE, batch=marker_for(KEY)), author_id=BOT_USER_ID + 1
    )
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)


@pytest.mark.parametrize(
    'expires_in', [timedelta(minutes=1), STALE], ids=['earlier', 'at reconcile']
)
async def test_reconcile_gives_up_an_expired_post_as_lost(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    check: ScriptedCheck,
    expires_in: timedelta,
) -> None:
    reminder = delivery(expires_at=clock.now() + expires_in)
    await publish_pending(publisher, fake, reminder, created=False)
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    assert check.calls == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'lost')
    (warning,) = logged(caplog, logging.WARNING)
    assert 'never arrived' in warning and 'it expired' in warning


async def test_reconcile_never_resends_a_post_that_expired_while_it_was_checked(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    checks: ResendChecks,
) -> None:
    # A long search, or a slow check, must not let a stale post out.
    item = delivery(expires_at=clock.now() + STALE + timedelta(seconds=1))
    await publish_pending(publisher, fake, item, created=False)
    await clock.advance(STALE)

    async def slow_check(
        records: Sequence[DeliveryRecord], settings: FeatureSettings
    ) -> ResendDecision:
        await clock.advance(timedelta(seconds=1))
        return RESEND

    checks.unregister(FEATURE, 'remind')
    checks.register(FEATURE, 'remind', slow_check)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'lost')


async def test_reconcile_gives_up_a_post_whose_message_was_not_stored(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    db: Database,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    await db.execute('UPDATE delivery_log SET payload = NULL')
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    assert (await record(ledger)).reason == 'lost'


async def test_reconcile_skips_a_post_whose_channel_is_gone(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    delete_channel(fake)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(skipped=1)

    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'channel-missing')


async def test_reconcile_skips_a_post_in_a_guild_the_bot_left(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    delete_channel(fake)
    fake.guilds.clear()
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(skipped=1)

    assert (await record(ledger)).reason == 'channel-missing'


async def test_reconcile_waits_while_the_guild_is_unavailable(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # After the bot reconnects, discord.py knows none of a guild's channels
    # until Discord sends the guild: they are unknown, not gone.
    await publish_pending(publisher, fake, delivery(), created=False)
    delete_channel(fake)
    fake.guild.unavailable = True
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(pending=1)

    assert (await record(ledger)).status is CLAIMED
    assert logged(caplog, logging.WARNING) == []
    fake.channels[CHANNEL_ID] = fake.channel
    fake.guild.unavailable = False
    assert await publisher.reconcile() == ReconcileReport(resent=1)
    assert len(fake.posts) == 1


@pytest.mark.parametrize(
    ('created', 'report'),
    [(True, ReconcileReport(confirmed=1)), (False, ReconcileReport(resent=1))],
    ids=['created', 'not created'],
)
async def test_reconcile_settles_a_post_in_the_channel_it_was_claimed_for(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
    created: bool,
    report: ReconcileReport,
) -> None:
    # An admin moves the feature to another channel after a send timed out.
    other = fake.add_channel(discord.TextChannel, OTHER_CHANNEL_ID)
    await publish_pending(publisher, fake, delivery(), created=created)
    await guild_settings.update(GUILD_ID, FEATURE, channel_id=OTHER_CHANNEL_ID)
    await clock.advance(STALE)

    assert await publisher.reconcile() == report

    (post,) = fake.posts
    assert post.channel_id == CHANNEL_ID
    other.history.assert_not_called()
    other.send.assert_not_awaited()


def revoke(fake: FakeDiscord, *names: str) -> None:
    """Take the permissions ``names`` away from the bot in the channel."""
    kept = dict(fake.channel.permissions_for.return_value)
    kept.update(dict.fromkeys(names, False))
    fake.channel.permissions_for.return_value = discord.Permissions(**kept)


# A post that can't be checked is never sent again.

PERMISSION_NAMES = {
    'read_message_history': 'Read Message History',
    'view_channel': 'View Channel',
}


@pytest.mark.parametrize('created', [True, False], ids=['created', 'not created'])
@pytest.mark.parametrize('missing', list(PERMISSION_NAMES))
async def test_reconcile_never_resends_a_post_it_cannot_search_for(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    check: ScriptedCheck,
    missing: str,
    created: bool,
) -> None:
    # Without Read Message History, Discord answers with an empty history,
    # not an error: once, that read as a post that never arrived, and it went
    # out again.
    await publish_pending(publisher, fake, delivery(), created=created)
    revoke(fake, missing)
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(pending=1)
    assert await publisher.reconcile() == ReconcileReport(pending=1)

    assert len(fake.posts) == (1 if created else 0)
    assert (await record(ledger)).status is CLAIMED
    fake.channel.history.assert_not_called()
    assert check.calls == []
    # Once a day, as a warning; at INFO in between.
    (warning,) = logged(caplog, logging.WARNING)
    assert PERMISSION_NAMES[missing] in warning
    assert 'never sent again unchecked' in warning


async def test_reconcile_gives_up_a_post_it_cannot_search_for_once_it_expires(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    revoke(fake, 'read_message_history')
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    await clock.advance(timedelta(hours=1))
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')
    # It may be missing: admins hear of it.
    (warning,) = logged(caplog, logging.WARNING)
    assert 'expired before KCPC could check' in warning


@pytest.mark.parametrize('cause', ['cannot search', 'cannot send', 'no check'])
async def test_reconcile_warns_once_per_channel_of_the_posts_it_holds(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    checks: ResendChecks,
    caplog: pytest.LogCaptureFixture,
    cause: str,
) -> None:
    # Two batches, one channel: admins fix the channel once.
    await publish_pending(publisher, fake, delivery(), created=False)
    await publish_pending(publisher, fake, delivery(KEY + ':2'), created=False)
    if cause == 'cannot search':
        revoke(fake, 'read_message_history')
    elif cause == 'cannot send':
        revoke(fake, 'send_messages')
    else:
        checks.unregister(FEATURE, 'remind')
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(pending=2)

    assert fake.posts == []
    assert len(logged(caplog, logging.WARNING)) == 1


@pytest.mark.parametrize(
    ('created', 'report'),
    [(True, ReconcileReport(confirmed=1)), (False, ReconcileReport(resent=1))],
    ids=['created', 'not created'],
)
async def test_reconcile_settles_a_post_once_it_can_search_again(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    created: bool,
    report: ReconcileReport,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=created)
    revoke(fake, 'read_message_history')
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    fake.channel.permissions_for.return_value = POST_PERMISSIONS

    assert await publisher.reconcile() == report

    assert len(fake.posts) == 1


async def test_reconcile_waits_for_a_post_whose_history_discord_forbids(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Discord may refuse what discord.py's cache thinks the bot may read.
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.history_errors.append(http_error(discord.Forbidden, 403, 'Missing Access'))
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(pending=1)

    assert fake.posts == []
    assert (await record(ledger)).status is CLAIMED
    (warning,) = logged(caplog, logging.WARNING)
    assert 'View Channel and Read Message History' in warning


@pytest.mark.parametrize(
    ('changes', 'reason'),
    [({'enabled': False}, 'disabled'), ({'channel_id': None}, 'no-channel')],
)
@pytest.mark.parametrize('cause', ['no permission', 'forbidden'])
async def test_reconcile_gives_up_a_post_it_cannot_search_for_once_its_feature_is_off(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
    check: ScriptedCheck,
    changes: dict[str, Any],
    reason: str,
    cause: str,
) -> None:
    # Not worth waiting for: it would never be sent again anyway.
    await publish_pending(publisher, fake, delivery(), created=False)
    if cause == 'forbidden':
        fake.history_always_fails = http_error(discord.Forbidden, 403, 'Missing Access')
    else:
        revoke(fake, 'read_message_history')
    await guild_settings.update(GUILD_ID, FEATURE, **changes)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, reason)
    assert check.calls == []


async def test_reconcile_gives_up_a_post_whose_history_discord_forbids_once_it_expires(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    fake.history_always_fails = http_error(discord.Forbidden, 403, 'Missing Access')
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    await clock.advance(timedelta(hours=1))

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')


@pytest.mark.parametrize(
    'error',
    [
        http_error(discord.DiscordServerError, 503),
        asyncio.TimeoutError(),
        aiohttp.ClientConnectionError(),
    ],
)
async def test_reconcile_gives_up_a_search_that_keeps_failing_once_it_expires(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    error: Exception,
) -> None:
    # Once, the claim was kept for ever.
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    fake.history_always_fails = error
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    await clock.advance(timedelta(hours=1))

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')


async def test_reconcile_gives_up_a_post_whose_guild_was_unavailable_until_expiry(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    delete_channel(fake)
    fake.guild.unavailable = True
    await clock.advance(STALE)
    assert await publisher.reconcile() == ReconcileReport(pending=1)
    await clock.advance(timedelta(hours=1))

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    assert (await record(ledger)).reason == 'expired'


# Before a resend: the feature on, and still wanting the post.


@pytest.mark.parametrize(
    ('changes', 'reason'),
    [({'enabled': False}, 'disabled'), ({'channel_id': None}, 'no-channel')],
)
async def test_reconcile_gives_up_a_post_whose_feature_was_turned_off(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
    check: ScriptedCheck,
    changes: dict[str, Any],
    reason: str,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    await guild_settings.update(GUILD_ID, FEATURE, **changes)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, reason)
    assert check.calls == []


@pytest.mark.parametrize('searchable', [True, False], ids=['searched', 'unsearchable'])
async def test_reconcile_gives_up_a_post_in_a_guild_the_allow_list_leaves_out(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    check: ScriptedCheck,
    searchable: bool,
) -> None:
    # Claimed while the guild was listed; the bot restarts without it.
    await publish_pending(publisher, fake, delivery(), created=False)
    if not searchable:
        revoke(fake, 'read_message_history')
    allow_list(fake, OTHER_GUILD_ID)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'unlisted')
    assert check.calls == []


async def test_reconcile_confirms_a_post_that_arrived_after_its_feature_was_turned_off(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=True)
    await guild_settings.update(GUILD_ID, FEATURE, enabled=False)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    assert (await record(ledger)).status is SENT


async def test_reconcile_confirms_an_expired_post_that_arrived(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    item = delivery(expires_at=clock.now() + timedelta(minutes=1))
    await publish_pending(publisher, fake, item, created=True)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    assert (await record(ledger)).status is SENT


async def test_reconcile_asks_the_features_check_with_its_current_settings(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
    check: ScriptedCheck,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.add_role(NEW_ROLE_ID)
    await guild_settings.update(GUILD_ID, FEATURE, role_id=NEW_ROLE_ID)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)

    [(keys, settings)] = check.calls
    assert keys == [KEY]
    assert settings.role_id == NEW_ROLE_ID


async def test_reconcile_asks_the_check_about_every_delivery_of_the_batch(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    check: ScriptedCheck,
) -> None:
    # Reminders of several workshops share a post: each may have changed.
    fake.channel.send.side_effect = failing_send(
        fake, asyncio.TimeoutError(), created=False
    )
    result = await publisher.publish([delivery(), delivery(KEY + ':2')], MESSAGE)
    assert result.outcome is PublishOutcome.PENDING
    fake.channel.send.side_effect = fake.post
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(resent=1)

    [(keys, _)] = check.calls
    assert sorted(keys) == [KEY, KEY + ':2']


async def test_reconcile_gives_up_a_post_its_feature_no_longer_wants(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    check: ScriptedCheck,
) -> None:
    # Such as a reminder of a workshop that has since moved: its stored text
    # gives the old time.
    check.decision = give_up('changed')
    await publish_pending(publisher, fake, delivery(), created=False)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'changed')


async def test_reconcile_waits_while_the_feature_cannot_tell(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    check: ScriptedCheck,
) -> None:
    # Such as just after a restart, before the feature has synced.
    check.decision = wait('unknown-revision')
    await publish_pending(publisher, fake, delivery(), created=False)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(pending=1)
    assert fake.posts == []
    assert (await record(ledger)).status is CLAIMED
    check.decision = RESEND
    assert await publisher.reconcile() == ReconcileReport(resent=1)
    assert len(fake.posts) == 1


async def test_reconcile_waits_for_a_feature_without_a_check(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    checks: ResendChecks,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Such as one whose extension isn't loaded: nothing can tell whether its
    # stored post is still right.
    checks.unregister(FEATURE, 'remind')
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(pending=1)

    assert fake.posts == []
    (warning,) = logged(caplog, logging.WARNING)
    assert 'No resend check' in warning
    await clock.advance(timedelta(hours=1))
    assert await publisher.reconcile() == ReconcileReport(lost=1)
    assert fake.posts == []


async def test_reconcile_does_not_ask_the_check_about_a_post_that_arrived(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    check: ScriptedCheck,
) -> None:
    check.decision = give_up('changed')
    await publish_pending(publisher, fake, delivery(), created=True)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    assert check.calls == []


@pytest.mark.parametrize(
    ('created', 'report'),
    [(True, ReconcileReport(confirmed=1)), (False, ReconcileReport(pending=1))],
    ids=['created', 'not created'],
)
async def test_reconcile_waits_while_it_cannot_send_a_resend(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    created: bool,
    report: ReconcileReport,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=created)
    revoke(fake, 'send_messages')
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == report

    assert len(fake.posts) == (1 if created else 0)
    warnings = logged(caplog, logging.WARNING)
    assert len(warnings) == (0 if created else 1)
    assert all('Send Messages' in warning for warning in warnings)


# publish never sends an expired post.


@pytest.mark.parametrize(
    'expires_in',
    [timedelta(minutes=-1), timedelta(0)],
    ids=['earlier', 'now'],
)
async def test_an_expired_delivery_is_recorded_as_skipped_and_not_sent(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    expires_in: timedelta,
) -> None:
    # Such as a weekly problem whose slot the bot catches up on late.
    item = delivery(expires_at=clock.now() + expires_in)

    result = await publisher.publish([item], MESSAGE)

    assert result == PublishResult(
        PublishOutcome.SKIPPED, reason='expired', keys=(KEY,)
    )
    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')
    again = await publisher.publish([item], MESSAGE)
    assert again.outcome is PublishOutcome.ALREADY_HANDLED
    assert fake.posts == []


async def test_a_group_with_one_expired_delivery_is_skipped_whole(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    items = [
        delivery(KEY, expires_at=clock.now() + timedelta(hours=1)),
        delivery(OTHER_KEY, expires_at=clock.now() - timedelta(minutes=1)),
    ]

    result = await publisher.publish(items, MESSAGE)

    assert (result.outcome, result.keys) == (PublishOutcome.SKIPPED, (KEY, OTHER_KEY))
    assert fake.posts == []
    assert [(await record(ledger, key)).status for key in (KEY, OTHER_KEY)] == [
        SKIPPED,
        SKIPPED,
    ]


async def test_an_expired_delivery_of_an_unconfigured_feature_records_nothing(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
) -> None:
    await guild_settings.update(GUILD_ID, FEATURE, enabled=False)
    item = delivery(expires_at=clock.now() - timedelta(minutes=1))

    result = await publisher.publish([item], MESSAGE)

    assert result.outcome is PublishOutcome.NOT_CONFIGURED
    assert await ledger_is_empty(ledger)


@pytest.mark.parametrize(
    'error',
    [
        http_error(discord.DiscordServerError, 503),
        asyncio.TimeoutError(),
        aiohttp.ClientConnectionError(),
    ],
)
async def test_reconcile_retries_a_search_that_failed(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    error: Exception,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.history_errors.append(error)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(pending=1)
    assert (await record(ledger)).status is CLAIMED
    assert await publisher.reconcile() == ReconcileReport(resent=1)


async def test_reconcile_skips_a_resend_that_discord_refuses(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.channel.send.side_effect = http_error(discord.Forbidden, 403)
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport(skipped=1)

    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'discord-403')


async def test_reconcile_leaves_a_recent_claim_alone(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    await clock.advance(STALE_AFTER)

    assert await publisher.reconcile() == ReconcileReport()

    fake.channel.history.assert_not_called()
    assert (await record(ledger)).status is CLAIMED
    await clock.advance(timedelta(seconds=1))
    assert await publisher.reconcile() == ReconcileReport(resent=1)


async def test_reconcile_leaves_a_batch_that_is_being_sent_alone(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    # A send can outlast stale_after while discord.py retries a 5xx; resending
    # the batch meanwhile would post it twice.
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_send(**kwargs: Any) -> MagicMock:
        started.set()
        await finish.wait()
        return await fake.post(**kwargs)

    fake.channel.send.side_effect = slow_send
    task = asyncio.create_task(publisher.publish([delivery()], MESSAGE))
    await asyncio.wait_for(started.wait(), timeout=5)
    await clock.advance(STALE)

    try:
        # Bounded, because a resend would wait for this same slow send.
        report = await asyncio.wait_for(publisher.reconcile(), timeout=5)
    finally:
        finish.set()

    assert report == ReconcileReport(pending=1)
    fake.channel.history.assert_not_called()
    assert (await task).outcome is PublishOutcome.SENT
    assert len(fake.posts) == 1


async def test_reconcile_carries_on_after_an_error_in_one_batch(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await publish_pending(publisher, fake, delivery(KEY), created=False)
    await publish_pending(publisher, fake, delivery(OTHER_KEY), created=False)
    fake.history_errors.append(RuntimeError('bug'))
    await clock.advance(STALE)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(resent=1, failed=1)

    (error,) = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert error.getMessage().startswith('Could not reconcile KCPC batch')
    assert error.exc_info is not None
    # The failed batch is still claimed, so the next run settles it.
    assert [(await record(ledger, key)).status for key in (KEY, OTHER_KEY)].count(
        CLAIMED
    ) == 1
    assert await publisher.reconcile() == ReconcileReport(resent=1)
    assert len(fake.posts) == 2


@pytest.mark.parametrize('trouble', ['history', 'settings'])
async def test_reconcile_gives_up_an_expired_post_whatever_the_error(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    guild_settings: GuildSettingsRepo,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str,
) -> None:
    # Once, an error that recurred kept even an expired claim for ever.
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    if trouble == 'history':
        fake.history_always_fails = RuntimeError('bug')
    else:
        # After publishing, which reads the settings too.
        monkeypatch.setattr(
            guild_settings,
            'get',
            AsyncMock(side_effect=sqlite3.OperationalError('database is locked')),
        )
    await clock.advance(STALE)
    caplog.clear()
    assert await publisher.reconcile() == ReconcileReport(failed=1)
    assert (await record(ledger)).status is CLAIMED
    await clock.advance(timedelta(hours=1))

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')
    # The error once, for admins; its repeat within the day only as information.
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage().split(':')[0] for r in errors] == [
        f'Could not reconcile KCPC batch {row.batch}'
    ]
    assert errors[0].exc_info is not None
    (given_up,) = [m for m in logged(caplog, logging.WARNING) if 'given up' in m]
    assert 'it expired before KCPC could check whether it arrived' in given_up
    assert 'reconciling it failed' in given_up
    # Settled: the next run has nothing to do.
    assert await publisher.reconcile() == ReconcileReport()


async def test_reconcile_gives_up_a_post_whose_check_fails_as_it_expires(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    checks: ResendChecks,
) -> None:
    item = delivery(expires_at=clock.now() + STALE + timedelta(seconds=1))
    await publish_pending(publisher, fake, item, created=False)
    await clock.advance(STALE)

    async def failing_check(
        records: Sequence[DeliveryRecord], settings: FeatureSettings
    ) -> ResendDecision:
        await clock.advance(timedelta(seconds=1))
        raise RuntimeError('bug')

    checks.unregister(FEATURE, 'remind')
    checks.register(FEATURE, 'remind', failing_check)

    assert await publisher.reconcile() == ReconcileReport(lost=1)

    assert fake.posts == []
    row = await record(ledger)
    assert (row.status, row.reason) == (SKIPPED, 'expired')


async def test_an_expired_post_that_cannot_be_given_up_is_tried_again(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    fake.history_always_fails = RuntimeError('bug')
    await clock.advance(STALE + timedelta(hours=1))
    caplog.clear()

    with monkeypatch.context() as patch:
        patch.setattr(
            ledger,
            'mark_skipped',
            AsyncMock(side_effect=sqlite3.OperationalError('database is locked')),
        )
        assert await publisher.reconcile() == ReconcileReport(failed=1)

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage().split(':')[0] for r in errors] == [
        f'Could not reconcile KCPC batch {marker_for(KEY)}',
        f'Could not give up expired KCPC batch {marker_for(KEY)}',
    ]
    assert all(r.exc_info is not None for r in errors)
    assert (await record(ledger)).status is CLAIMED
    assert await publisher.reconcile() == ReconcileReport(lost=1)
    assert fake.posts == []
    assert (await record(ledger)).reason == 'expired'


def confirm_failing_once(
    ledger: DeliveryLedger,
    monkeypatch: pytest.MonkeyPatch,
    before: Callable[[], Any] | None = None,
) -> list[str]:
    """Make the ledger's next confirm fail, after awaiting ``before()`` if
    given; return the batches whose confirm was asked for."""
    real = ledger.confirm
    asked: list[str] = []

    async def confirm(batch: str, message_id: int) -> None:
        asked.append(batch)
        if len(asked) == 1:
            if before is not None:
                await before()
            raise sqlite3.OperationalError('database is locked')
        await real(batch, message_id)

    monkeypatch.setattr(ledger, 'confirm', confirm)
    return asked


async def test_an_expired_post_found_but_not_confirmed_is_left_to_be_found(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # It went out: given up, it would count as never posted.
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=True)
    await clock.advance(STALE + timedelta(hours=1))
    confirm_failing_once(ledger, monkeypatch)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport(failed=1)
    assert (await record(ledger)).status is CLAIMED
    assert not [m for m in logged(caplog, logging.WARNING) if 'given up' in m]
    (error,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert 'database is locked' in error.getMessage()

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    (post,) = fake.posts
    row = await record(ledger)
    assert (row.status, row.message_id) == (SENT, post.id)


async def test_a_post_sent_again_but_not_confirmed_as_it_expires_is_left_to_be_found(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Discord took long enough over the resend for the post to expire.
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    await clock.advance(STALE)
    confirm_failing_once(
        ledger, monkeypatch, before=lambda: clock.advance(timedelta(hours=1))
    )

    assert await publisher.reconcile() == ReconcileReport(failed=1)
    assert (await record(ledger)).status is CLAIMED

    assert await publisher.reconcile() == ReconcileReport(confirmed=1)

    (post,) = fake.posts
    row = await record(ledger)
    assert (row.status, row.message_id) == (SENT, post.id)


@pytest.mark.parametrize('outcome', ['sent', 'refused'])
async def test_a_batch_its_send_settled_after_the_run_listed_it_is_left_alone(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    # A send that outlived stale_after, through discord.py's retries, ended
    # as the run settled other batches: it is neither counted nor resent.
    await publish_pending(publisher, fake, delivery(), created=outcome == 'sent')
    await clock.advance(STALE)
    real = ledger.stale_batches

    async def listed_then_settled(claimed_before: datetime) -> Any:
        stale = await real(claimed_before)
        if outcome == 'sent':
            await ledger.confirm(stale[0][0].batch, fake.posts[0].id)
        else:
            await ledger.mark_skipped(stale[0][0].batch, 'discord-403')
        return stale

    monkeypatch.setattr(ledger, 'stale_batches', listed_then_settled)
    caplog.clear()

    assert await publisher.reconcile() == ReconcileReport()

    fake.channel.history.assert_not_called()
    assert fake.channel.send.await_count == 1
    assert not logged(caplog, logging.WARNING)


async def test_a_batch_no_longer_claimed_is_not_reported_as_given_up(
    publisher: DiscordPublisher,
    fake: FakeDiscord,
    ledger: DeliveryLedger,
    clock: FakeClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As for one forgotten because it couldn't be sent: nothing was given up.
    item = delivery(expires_at=clock.now() + timedelta(hours=1))
    await publish_pending(publisher, fake, item, created=False)
    fake.history_always_fails = http_error(discord.DiscordServerError, 503)
    await clock.advance(STALE + timedelta(hours=1))
    monkeypatch.setattr(ledger, 'mark_skipped', AsyncMock(return_value=0))
    caplog.clear()

    with caplog.at_level(logging.INFO, logger=PUBLISHER_LOGGER):
        report = await publisher.reconcile()

    # Not counted as lost, either.
    assert report == ReconcileReport()
    assert not [m for m in logged(caplog, logging.WARNING) if 'given up' in m]
    assert (
        f'KCPC batch {marker_for(KEY)} was no longer claimed, so it was not given '
        'up (expired).'
    ) in logged(caplog, logging.INFO)


async def test_reconcile_waits_until_the_bot_is_logged_in(
    publisher: DiscordPublisher, fake: FakeDiscord, clock: FakeClock
) -> None:
    await publish_pending(publisher, fake, delivery(), created=False)
    fake.bot.user = None
    await clock.advance(STALE)

    assert await publisher.reconcile() == ReconcileReport()

    fake.channel.history.assert_not_called()


@dataclass(frozen=True)
class Run:
    """One run of the bot's publishing side, on a kcpc.db file."""

    db: Database
    settings: GuildSettingsRepo
    ledger: DeliveryLedger
    publisher: DiscordPublisher

    @classmethod
    async def start(cls, path: Path, fake: FakeDiscord, clock: FakeClock) -> 'Run':
        db = await open_database(path)
        settings = GuildSettingsRepo(db, clock, default_registry())
        ledger = DeliveryLedger(db, clock)
        checks = ResendChecks()
        checks.register(FEATURE, 'remind', always_resend)
        publisher = DiscordPublisher(fake.bot, settings, ledger, clock, checks=checks)
        return cls(db, settings, ledger, publisher)

    async def crash_while_sending(
        self, fake: FakeDiscord, item: Delivery, *, reached_discord: bool
    ) -> None:
        """Publish ``item``, and crash while Discord has the send in hand.

        With ``reached_discord``, Discord has created the message by then. The
        publish stops dead and the database connection goes, so only what the
        ledger committed, and what Discord received, outlive the run.
        """
        in_flight = asyncio.Event()

        async def send_then_crash(**kwargs: Any) -> None:
            if reached_discord:
                await fake.post(**kwargs)
            in_flight.set()
            await asyncio.Event().wait()  # the crash comes before any answer

        fake.channel.send.side_effect = send_then_crash
        publishing = asyncio.create_task(self.publisher.publish([item], MESSAGE))
        await asyncio.wait_for(in_flight.wait(), timeout=5)
        publishing.cancel()
        await asyncio.wait({publishing})
        await self.db.close()
        fake.channel.send.side_effect = fake.post


@pytest.mark.parametrize(
    ('reached_discord', 'expires_in', 'report', 'settled', 'posts'),
    [
        (True, timedelta(hours=1), ReconcileReport(confirmed=1), (SENT, None), 1),
        (False, timedelta(hours=1), ReconcileReport(resent=1), (SENT, None), 1),
        (False, timedelta(minutes=5), ReconcileReport(lost=1), (SKIPPED, 'lost'), 0),
    ],
    ids=['it reached Discord', 'it did not', 'it did not, and it is too late now'],
)
async def test_a_post_cut_off_by_a_crash_is_settled_once_the_bot_restarts(
    tmp_path: Path,
    fake: FakeDiscord,
    clock: FakeClock,
    reached_discord: bool,
    expires_in: timedelta,
    report: ReconcileReport,
    settled: tuple[DeliveryStatus, str | None],
    posts: int,
) -> None:
    path = tmp_path / 'kcpc.db'
    reminder = delivery(expires_at=clock.now() + expires_in)
    crashed = await Run.start(path, fake, clock)
    await crashed.settings.update(
        GUILD_ID, FEATURE, enabled=True, channel_id=CHANNEL_ID, role_id=ROLE_ID
    )
    await crashed.crash_while_sending(fake, reminder, reached_discord=reached_discord)

    await clock.advance(timedelta(minutes=10))  # the bot is down for a while
    restarted = await Run.start(path, fake, clock)

    assert await restarted.publisher.reconcile() == report
    row = await record(restarted.ledger)
    assert (row.status, row.reason) == settled
    assert len(fake.posts) == posts
    if posts:
        assert row.message_id == fake.posts[0].id
    # Nothing more is posted: the claim is settled for good.
    await clock.advance(STALE)
    assert await restarted.publisher.reconcile() == ReconcileReport()
    assert (await restarted.publisher.publish([reminder], MESSAGE)).outcome is (
        PublishOutcome.ALREADY_HANDLED
    )
    assert len(fake.posts) == posts
