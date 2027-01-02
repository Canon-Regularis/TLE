"""Posts automatic KCPC messages to Discord, each delivery at most once.

``DiscordPublisher`` implements ``core.publishing.Publisher`` on the delivery
ledger (``tle.kcpc.core.ledger``). It claims the deliveries, sends one
message whose footer carries the batch marker, then confirms the batch, or marks
it skipped if Discord refused the message. When the outcome of a send is unknown
(a timeout, a Discord 5xx, or an unexpected error once the send has begun) the
batch stays claimed, and ``reconcile`` later looks for the marker in the
channel: a post that is there is confirmed, and one that is not is sent again
while it is still worth sending: unexpired, its feature on, and wanted by its
feature's ``ResendCheck``. A post that can't be looked for, as the bot can't
read the channel's history, is never sent again; it waits until it can be, or
until it expires. Every send of a batch carries the same nonce, so Discord also
answers a repeat within a few minutes with the first post.

Call ``publish`` outside any database transaction (see ``Publisher.publish``).
"""

import asyncio
import hashlib
import logging
from collections import Counter
from collections.abc import Hashable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import TypeAlias

import aiohttp
import discord
from discord.ext import commands

from tle.kcpc.bot.embeds import find_batch_marker, to_embed
from tle.kcpc.core.clock import Clock
from tle.kcpc.core.ledger import (
    Delivery,
    DeliveryLedger,
    DeliveryRecord,
    DeliveryStatus,
)
from tle.kcpc.core.messages import OutgoingMessage
from tle.kcpc.core.publishing import (
    PublishOutcome,
    PublishResult,
    ResendChecks,
    Verdict,
    key_prefix,
)
from tle.kcpc.core.settings import FeatureSettings, GuildSettingsRepo
from tle.util import discord_common

logger = logging.getLogger(__name__)

# The guild channels posts can go to. Announcement channels are TextChannels.
PostChannel: TypeAlias = discord.TextChannel | discord.Thread | discord.VoiceChannel

# What the bot needs in a channel to post there, and to find its posts again
# when reconciling. Sending in a thread takes a permission of its own.
_POST_PERMISSIONS = (
    'view_channel',
    'send_messages',
    'embed_links',
    'read_message_history',
)
_THREAD_POST_PERMISSIONS = (
    'view_channel',
    'send_messages_in_threads',
    'embed_links',
    'read_message_history',
)

# What the bot needs to search a channel for its posts. Without Read Message
# History, Discord answers with an empty history rather than an error, which
# would look like a post that never arrived.
_SEARCH_PERMISSIONS = ('view_channel', 'read_message_history')

# Failures after which a request may or may not have reached Discord.
_NETWORK_ERRORS = (asyncio.TimeoutError, aiohttp.ClientError, OSError)

# reconcile reads every message sent in a post's channel since a few minutes
# before the claim (the margin allows for the bot's clock running ahead of
# Discord's), newest first, so the latest attempt is met first. The claim time
# never changes, so the search covers every attempt. A channel with more
# messages than the scan limit since then can't be searched in full, so a post
# missing from what was read may still be there: it is skipped, not resent.
_HISTORY_MARGIN = timedelta(minutes=5)
_HISTORY_SCAN_LIMIT = 1000

_NONCE_LENGTH = 25  # the longest nonce Discord accepts


@dataclass(frozen=True)
class ReconcileReport:
    """What one ``reconcile`` run did, in batches.

    - confirmed: the post was found in its channel, so it is marked sent.
    - resent: it was not found and still worth sending, so it was sent again.
    - lost: given up without being found: it expired before it could be found
      or sent again, has no stored message, its feature was turned off or
      ALLOWED_GUILD_IDS leaves its guild out, or its feature no longer wants
      it.
    - skipped: its channel is gone, the channel's history is too long to
      search in full, or Discord refused the resend.
    - pending: left for the next run, because the bot can't read the channel's
      history or send there, Discord could not be reached, the guild is
      unavailable, its feature can't tell yet (or has no resend check), the
      resend failed unexpectedly, or the batch is being sent right now.
    - failed: settling it raised an unexpected error, which was logged; it
      is tried again on the next run. Once it has expired, it is given up as
      lost instead, unless the error came once its post was found or sent
      again: then the next run finds the post.

    A batch that its own send settled after this run listed it counts in
    none of them.
    """

    confirmed: int = 0
    resent: int = 0
    lost: int = 0
    skipped: int = 0
    pending: int = 0
    failed: int = 0


class _Settled(Enum):
    """How ``reconcile`` settled one batch: a field of ``ReconcileReport``."""

    CONFIRMED = 'confirmed'
    RESENT = 'resent'
    LOST = 'lost'
    SKIPPED = 'skipped'
    PENDING = 'pending'
    FAILED = 'failed'
    # Settled meanwhile by something else: counted in no field.
    ELSEWHERE = 'elsewhere'


_RESEND_SETTLED = {
    PublishOutcome.SENT: _Settled.RESENT,
    PublishOutcome.SKIPPED: _Settled.SKIPPED,
    PublishOutcome.PENDING: _Settled.PENDING,
}


class _HistoryTooLong(Exception):
    """A channel had too many messages since a claim to search them all."""


class _PostMayExist(Exception):
    """Settling a batch failed once its post was found, or sent again: the
    post may be in its channel, so the batch is left for the next run to
    find it, even if it has expired. The error is its ``__cause__``.
    """


class DiscordPublisher:
    """Posts features' messages in each guild's feature channel, via the ledger."""

    def __init__(
        self,
        bot: commands.Bot,
        settings: GuildSettingsRepo,
        ledger: DeliveryLedger,
        clock: Clock,
        *,
        stale_after: timedelta = timedelta(minutes=2),
        alert_interval: timedelta = timedelta(days=1),
        checks: ResendChecks | None = None,
    ) -> None:
        """``checks`` are the features' resend checks, shared with what
        registers them (``KcpcServices.resend_checks``).
        """
        self._bot = bot
        self._settings = settings
        self._ledger = ledger
        self._clock = clock
        self._checks = ResendChecks() if checks is None else checks
        self._stale_after = stale_after
        self._alerts = _Throttle(clock, alert_interval)
        # Batches being sent right now. discord.py retries 5xx responses itself,
        # so a send can outlast stale_after, and reconciling its batch meanwhile
        # could post it twice. This guard only works if the bot publishes and
        # reconciles through one instance, KcpcServices.publisher, so features
        # must never build a DiscordPublisher of their own.
        self._sending: set[str] = set()

    async def publish(
        self, deliveries: Sequence[Delivery], message: OutgoingMessage
    ) -> PublishResult:
        """Post ``message`` once for the deliveries that are not in the ledger yet.

        The deliveries must share a guild and a feature, else ``ValueError``.
        The post goes to the feature's channel, mentioning the feature's role if
        ``message.mention_role`` is set. ``PublishOutcome`` lists the outcomes.

        Call it outside any database transaction, else ``RuntimeError``: the
        claim must be committed before the post is sent (``Publisher.publish``
        explains why). The check comes first, so misuse fails even while the
        feature is off.

        A post with a delivery whose ``expires_at`` has passed is never sent:
        its deliveries are recorded as skipped ('expired'). Nor is one in a
        guild that ALLOWED_GUILD_IDS leaves out: as for a feature turned off,
        nothing is recorded ('unlisted').
        """
        self._ledger.require_outside_transaction()
        guild_id, feature = _scope(deliveries)
        if not discord_common.bot_works_in(self._bot, guild_id):
            return PublishResult(PublishOutcome.NOT_CONFIGURED, reason='unlisted')
        config = await self._settings.get(guild_id, feature)
        if not config.enabled:
            return PublishResult(PublishOutcome.NOT_CONFIGURED, reason='disabled')
        if config.channel_id is None:
            return PublishResult(PublishOutcome.NOT_CONFIGURED, reason='no-channel')
        channel = self._post_channel(guild_id, config.channel_id)
        if channel is None:
            if self._guild_unavailable(guild_id):
                # Not for admins to fix: the channel is back once Discord sends
                # the guild, so the caller can simply try again later.
                logger.info(
                    'Guild %d is unavailable, so a KCPC %s post was not sent',
                    guild_id,
                    feature,
                )
                return PublishResult(
                    PublishOutcome.UNDELIVERABLE, reason='guild-unavailable'
                )
            return self._undeliverable(
                guild_id, config.channel_id, feature, 'channel-missing'
            )
        missing = missing_post_permissions(channel)
        if missing:
            reason = 'missing-permissions: ' + ', '.join(missing)
            return self._undeliverable(guild_id, channel.id, feature, reason)
        if self._any_expired(deliveries):
            return await self._skip_expired(deliveries, feature)
        role = self._mention_role(channel, feature, config, message)
        claimed, batch = await self._ledger.claim(
            deliveries, channel_id=channel.id, message=message
        )
        if batch is None:
            return PublishResult(PublishOutcome.ALREADY_HANDLED)
        result = await self._send(channel, feature, batch, message, role)
        return replace(result, keys=tuple(delivery.key for delivery in claimed))

    async def reconcile(self) -> ReconcileReport:
        """Settle the batches claimed over ``stale_after`` ago and still unconfirmed.

        Each post is looked for in its channel. A post that is there is
        confirmed. One that is not is sent again under the same batch if every
        delivery is unexpired, the message was stored, its feature is on, and
        the feature's resend check wants it; otherwise it is given up as lost,
        or left for the next run while the feature can't tell. A post that
        can't be looked for, as the bot can't read the channel's history,
        waits, and is never sent again while unchecked. Anything past its
        expiry is given up, even if settling it raises, unless the error came
        once its post was found or sent again: the next run finds that post.
        An error in one batch is logged, and the others still run.
        """
        bot_user = self._bot.user
        if bot_user is None:  # not logged in, so our own posts can't be recognised
            return ReconcileReport()
        stale = await self._ledger.stale_batches(self._clock.now() - self._stale_after)
        counts: Counter[_Settled] = Counter()
        for records in stale:
            counts[await self._settle_safely(records, bot_user.id)] += 1
        report = ReconcileReport(
            confirmed=counts[_Settled.CONFIRMED],
            resent=counts[_Settled.RESENT],
            lost=counts[_Settled.LOST],
            skipped=counts[_Settled.SKIPPED],
            pending=counts[_Settled.PENDING],
            failed=counts[_Settled.FAILED],
        )
        if stale:
            logger.info('Reconciled %d unconfirmed KCPC posts: %s', len(stale), report)
        return report

    def can_post(self, guild_id: int, channel_id: int) -> bool:
        """Whether Discord would let a post to the guild's channel
        ``channel_id`` out now, as ``publish`` checks before sending: the channel
        exists in the guild, can take posts, and the bot has the permissions of
        ``missing_post_permissions`` there. The feature's settings, and
        ALLOWED_GUILD_IDS, are the caller's to check.
        """
        channel = self._post_channel(guild_id, channel_id)
        return channel is not None and not missing_post_permissions(channel)

    def _post_channel(
        self, guild_id: int, channel_id: int | None
    ) -> PostChannel | None:
        """The guild's channel ``channel_id``, if it exists and can take posts."""
        channel = None if channel_id is None else self._bot.get_channel(channel_id)
        if isinstance(channel, PostChannel) and channel.guild.id == guild_id:
            return channel
        return None

    def _off_reason(self, guild_id: int, config: FeatureSettings) -> str | None:
        """Why the feature can't post in the guild now, as in ``_OFF_TEXT``:
        'unlisted' if ALLOWED_GUILD_IDS leaves the guild out, else as
        ``_off_reason`` says; None if it can.
        """
        if not discord_common.bot_works_in(self._bot, guild_id):
            return 'unlisted'
        return _off_reason(config)

    def _guild_unavailable(self, guild_id: int) -> bool:
        """Whether the bot is in the guild, but Discord hasn't sent its channels.

        After the bot (re)connects, discord.py knows none of a guild's channels
        until Discord sends the guild, which takes as long as any outage there.
        Its channels are unknown then, not gone. A guild the bot has left is not
        unavailable, but unknown.
        """
        guild = self._bot.get_guild(guild_id)
        return guild is not None and guild.unavailable

    def _undeliverable(
        self, guild_id: int, channel_id: int, feature: str, reason: str
    ) -> PublishResult:
        self._alert(
            (guild_id, channel_id, reason),
            "KCPC can't post %s messages in channel %d of guild %d (%s). Nothing "
            'is posted there until an admin fixes it, e.g. with /kcpc channel.',
            feature,
            channel_id,
            guild_id,
            reason,
        )
        return PublishResult(PublishOutcome.UNDELIVERABLE, reason=reason)

    def _mention_role(
        self,
        channel: PostChannel,
        feature: str,
        config: FeatureSettings,
        message: OutgoingMessage,
    ) -> discord.Role | None:
        """The feature's role, if it has one and the message wants it mentioned.

        A role that no longer exists is reported, and the post goes out without
        a mention. A role that Discord would not notify in ``channel`` (see
        ``can_ping_role``) is reported too, but still mentioned: that is
        harmless, and the mention notifies the role once an admin fixes it.
        """
        if not message.mention_role or config.role_id is None:
            return None
        role = channel.guild.get_role(config.role_id)
        if role is None:
            self._alert(
                (channel.guild.id, channel.id, 'role-missing'),
                'The KCPC %s role %d no longer exists in guild %d, so posts go '
                'out without a mention. Set a new one with /kcpc role.',
                feature,
                config.role_id,
                channel.guild.id,
            )
        elif not can_ping_role(channel, role):
            self._alert(
                (channel.guild.id, channel.id, 'role-unpingable'),
                'KCPC %s posts in channel %d of guild %d mention role %d, but '
                "Discord notifies nobody: the role isn't mentionable, and the bot "
                'lacks Mention @everyone, @here and All Roles there. Allow anyone '
                'to mention the role, or give the bot that permission in the '
                'channel.',
                feature,
                channel.id,
                channel.guild.id,
                role.id,
            )
        return role

    async def _send(
        self,
        channel: PostChannel,
        feature: str,
        batch: str,
        message: OutgoingMessage,
        role: discord.Role | None,
    ) -> PublishResult:
        """Send a claimed batch, and settle it in the ledger if the outcome is known."""
        self._sending.add(batch)
        try:
            return await self._send_and_record(channel, feature, batch, message, role)
        finally:
            self._sending.discard(batch)

    async def _send_and_record(
        self,
        channel: PostChannel,
        feature: str,
        batch: str,
        message: OutgoingMessage,
        role: discord.Role | None,
    ) -> PublishResult:
        try:
            fitted = message.within_discord_limits()
            content = _content(fitted.content, role)
            embed = to_embed(fitted, batch=batch)
            allowed_mentions = _allowed_mentions(role)
        except Exception:
            # A bug stopped the post before anything reached Discord, so free
            # the deliveries to be claimed again.
            await self._ledger.release(batch)
            raise
        # Once the send has begun the claim is never released: whatever fails,
        # the message may exist.
        try:
            sent = await channel.send(
                content=content,
                embed=embed,
                allowed_mentions=allowed_mentions,
                nonce=_nonce(channel.id, batch),
            )
        except discord.HTTPException as exc:
            return await self._after_http_error(channel, feature, batch, exc)
        except _NETWORK_ERRORS as exc:
            reason = 'timeout' if isinstance(exc, asyncio.TimeoutError) else 'network'
            return self._leave_claimed(channel, feature, batch, reason, exc)
        except Exception as exc:
            # discord.py reads Discord's answer after the message was created
            # (decoding it, the rate limit headers, building the Message), so
            # this can come after a successful post.
            return self._leave_claimed(
                channel,
                feature,
                batch,
                'unexpected-error',
                exc,
                level=logging.ERROR,
                exc_info=exc,
            )
        # A cancellation leaves the batch claimed for the reconciler, since the
        # message may be on its way; so does a failed confirm, since the
        # reconciler will find the message.
        await self._ledger.confirm(batch, sent.id)
        logger.info(
            'Posted KCPC %s batch %s in channel %d as message %d',
            feature,
            batch,
            channel.id,
            sent.id,
        )
        return PublishResult(PublishOutcome.SENT, message_id=sent.id)

    async def _after_http_error(
        self,
        channel: PostChannel,
        feature: str,
        batch: str,
        exc: discord.HTTPException,
    ) -> PublishResult:
        """Settle a batch whose send failed with an HTTP error from Discord."""
        if exc.status >= 500 or exc.status == 429:
            # A 5xx may have created the message anyway, and a 429 (after
            # discord.py's own retries) means try later: the reconciler checks
            # the channel, then resends if the post is still due.
            return self._leave_claimed(
                channel, feature, batch, f'discord-{exc.status}', exc
            )
        if isinstance(exc, (discord.Forbidden, discord.NotFound)):
            # Missing access or a deleted channel: for admins to fix.
            reason, level = f'discord-{exc.status}', logging.WARNING
        else:
            # Discord rejected the message itself, which is a bug here.
            reason, level = f'rejected-{exc.status}', logging.ERROR
        await self._ledger.mark_skipped(batch, reason)
        self._alert(
            (channel.guild.id, channel.id, reason),
            'Discord refused a KCPC %s post (batch %s) in channel %d of guild %d, '
            'so it was skipped: %s',
            feature,
            batch,
            channel.id,
            channel.guild.id,
            exc,
            level=level,
        )
        return PublishResult(PublishOutcome.SKIPPED, reason=reason)

    def _leave_claimed(
        self,
        channel: PostChannel,
        feature: str,
        batch: str,
        reason: str,
        exc: Exception,
        *,
        level: int = logging.WARNING,
        exc_info: BaseException | None = None,
    ) -> PublishResult:
        self._alert(
            (channel.guild.id, channel.id, reason),
            'Sending a KCPC %s post (batch %s) to channel %d failed (%r). The '
            'reconciler will check whether it arrived.',
            feature,
            batch,
            channel.id,
            exc,
            level=level,
            exc_info=exc_info,
        )
        return PublishResult(PublishOutcome.PENDING, reason=reason)

    async def _settle_safely(
        self, records: Sequence[DeliveryRecord], bot_user_id: int
    ) -> _Settled:
        """``_settle`` one batch, unless it is being sent. An error is logged,
        and the batch is left for the next run, unless it has expired: then it
        is given up, whatever failed, unless its post may be in its channel.
        """
        batch = records[0].batch
        if batch in self._sending:
            return _Settled.PENDING
        try:
            # A send that outlived stale_after may have ended since the run
            # listed the batch; its outcome is in the ledger by now.
            current = await self._ledger.batch_records(batch)
            if not any(record.status is DeliveryStatus.CLAIMED for record in current):
                logger.info('KCPC batch %s was settled meanwhile', batch)
                return _Settled.ELSEWHERE
            return await self._settle(records, bot_user_id)
        except Exception as exc:
            post_may_exist = isinstance(exc, _PostMayExist)
            error = exc.__cause__ if post_may_exist and exc.__cause__ else exc
            self._alert(
                ('reconcile', batch),
                'Could not reconcile KCPC batch %s: %s',
                batch,
                error,
                level=logging.ERROR,
                exc_info=error,
            )
            # Read again: the deadline may have passed as it ran. An expired
            # batch is given up whatever failed, or an error that recurs, such
            # as one in reading its channel, would keep it claimed for ever;
            # but not one whose post may be there, which the next run finds.
            if post_may_exist or not self._any_expired(records):
                return _Settled.FAILED
            try:
                return await self._expire(
                    records[0], f'reconciling it failed ({exc!r})'
                )
            except Exception as give_up_exc:
                self._alert(
                    ('reconcile-expire', batch),
                    'Could not give up expired KCPC batch %s: %s',
                    batch,
                    give_up_exc,
                    level=logging.ERROR,
                    exc_info=give_up_exc,
                )
                return _Settled.FAILED

    async def _settle(
        self, records: Sequence[DeliveryRecord], bot_user_id: int
    ) -> _Settled:
        first = records[0]
        expired = self._any_expired(records)
        config = await self._settings.get(first.guild_id, first.feature)
        channel = self._post_channel(first.guild_id, first.channel_id)
        if channel is None:
            if self._guild_unavailable(first.guild_id):
                if expired:
                    return await self._expire(first, 'the guild was unavailable')
                logger.info(
                    'Guild %d is unavailable, so KCPC batch %s waits for it',
                    first.guild_id,
                    first.batch,
                )
                return _Settled.PENDING
            await self._skip(
                first,
                'channel-missing',
                'KCPC gave up on a %s post (batch %s): channel %s of guild %d is gone.',
                first.feature,
                first.batch,
                first.channel_id,
                first.guild_id,
            )
            return _Settled.SKIPPED
        # First: without Read Message History, the history comes back empty, as
        # if the post had never arrived (without View Channel, Discord refuses).
        unsearchable = discord_common.missing_permissions(
            channel, channel.guild.me, _SEARCH_PERMISSIONS
        )
        if unsearchable:
            return await self._unverifiable(
                first, channel, config, expired, unsearchable
            )
        claimed_at = min(record.claimed_at for record in records)
        try:
            post = await self._find_post(channel, first.batch, claimed_at, bot_user_id)
        except discord.Forbidden:
            return await self._unverifiable(
                first, channel, config, expired, _SEARCH_PERMISSIONS
            )
        except _HistoryTooLong:
            await self._skip(
                first,
                'history-too-long',
                '%d or more messages were sent in channel %d of guild %d since a '
                'KCPC %s post (batch %s) was claimed, more than KCPC reads, so it '
                "can't tell whether the post arrived. It was skipped rather than "
                'risk posting it twice.',
                _HISTORY_SCAN_LIMIT,
                channel.id,
                first.guild_id,
                first.feature,
                first.batch,
            )
            return _Settled.SKIPPED
        except (discord.HTTPException, *_NETWORK_ERRORS) as exc:
            if expired:
                return await self._expire(
                    first, f'searching its channel kept failing ({exc!r})'
                )
            logger.info(
                'Could not search channel %d for KCPC batch %s (%r); will retry',
                channel.id,
                first.batch,
                exc,
            )
            return _Settled.PENDING
        if post is not None:
            # It went out, whatever has changed since.
            try:
                await self._ledger.confirm(first.batch, post.id)
            except Exception as exc:
                raise _PostMayExist from exc
            return _Settled.CONFIRMED
        return await self._resend_or_give_up(channel, records, config)

    async def _unverifiable(
        self,
        first: DeliveryRecord,
        channel: PostChannel,
        config: FeatureSettings,
        expired: bool,
        missing: Sequence[str],
    ) -> _Settled:
        """A post whose channel can't be searched: never sent again unchecked.
        It waits until the bot can search, unless it has expired, its feature
        was turned off, or ALLOWED_GUILD_IDS leaves its guild out.
        """
        if expired:
            return await self._expire(first, "its channel's history couldn't be read")
        off = self._off_reason(first.guild_id, config)
        if off is not None:
            return await self._give_up(first, off, _OFF_TEXT[off], alert=False)
        self._alert(
            (first.guild_id, channel.id, 'unverifiable'),
            "KCPC can't read the history of channel %d in guild %d, so it can't "
            'tell whether a %s post (batch %s) arrived. It is never sent again '
            'unchecked: give the bot %s there, or it is given up once it expires.',
            channel.id,
            first.guild_id,
            first.feature,
            first.batch,
            discord_common.permission_names(missing),
        )
        return _Settled.PENDING

    async def _find_post(
        self,
        channel: PostChannel,
        batch: str,
        claimed_at: datetime,
        bot_user_id: int,
    ) -> discord.Message | None:
        """The bot's post with ``batch``'s marker, if one was sent since the claim.

        Every message from ``_HISTORY_MARGIN`` before the claim until now is
        read, newest first. ``_HistoryTooLong`` if there are
        ``_HISTORY_SCAN_LIMIT`` or more, since the post could be among the
        messages not read.
        """
        after = discord.utils.time_snowflake(claimed_at - _HISTORY_MARGIN)
        history = channel.history(
            limit=_HISTORY_SCAN_LIMIT,
            after=discord.Object(id=after),
            oldest_first=False,
        )
        read = 0
        async for message in history:
            if message.author.id == bot_user_id and find_batch_marker(message) == batch:
                return message
            read += 1
        if read >= _HISTORY_SCAN_LIMIT:
            raise _HistoryTooLong
        return None

    def _any_expired(self, deliveries: Sequence[Delivery | DeliveryRecord]) -> bool:
        now = self._clock.now()
        return any(
            delivery.expires_at is not None and delivery.expires_at <= now
            for delivery in deliveries
        )

    async def _skip_expired(
        self, deliveries: Sequence[Delivery], feature: str
    ) -> PublishResult:
        """Record a post that expired before it was sent as skipped, unsent."""
        recorded = [
            delivery.key
            for delivery in deliveries
            if await self._ledger.record_skip(delivery, 'expired')
        ]
        if not recorded:
            return PublishResult(PublishOutcome.ALREADY_HANDLED)
        logger.info(
            'A KCPC %s post (%s) expired before it was sent, so it was skipped',
            feature,
            ', '.join(recorded),
        )
        return PublishResult(
            PublishOutcome.SKIPPED, reason='expired', keys=tuple(recorded)
        )

    async def _resend_or_give_up(
        self,
        channel: PostChannel,
        records: Sequence[DeliveryRecord],
        config: FeatureSettings,
    ) -> _Settled:
        """Send a post that never arrived again, unless it is no longer possible
        or worth it: its message was not stored, a delivery has expired, its
        feature was turned off or ALLOWED_GUILD_IDS leaves its guild out, or
        its feature's resend check doesn't want it.
        It waits while the bot can't send there or the feature can't tell.

        Expiry is read from the clock here, and again after the check: the
        search before, and the check, can take a while.
        """
        first = records[0]
        if first.payload is None or self._any_expired(records):
            return await self._lose(channel, first)
        off = self._off_reason(first.guild_id, config)
        if off is not None:
            return await self._give_up(first, off, _OFF_TEXT[off], alert=False)
        missing = missing_post_permissions(channel)
        if missing:
            self._alert(
                (first.guild_id, channel.id, 'cannot-resend'),
                'A KCPC %s post (batch %s) never arrived in channel %d of guild %d, '
                'and the bot lacks %s there to send it again. It waits, and is '
                'given up once it expires.',
                first.feature,
                first.batch,
                channel.id,
                first.guild_id,
                discord_common.permission_names(missing),
            )
            return _Settled.PENDING
        check = self._checks.check_for(first)
        if check is None:
            self._alert(
                ('no-check', first.feature, key_prefix(first.key)),
                'No resend check is registered for KCPC %s posts (%s), so batch %s '
                "isn't sent again: it waits, and is given up once it expires.",
                first.feature,
                key_prefix(first.key),
                first.batch,
            )
            return _Settled.PENDING
        decision = await check(records, config)
        if decision.verdict is Verdict.WAIT:
            logger.info(
                "KCPC batch %s waits: its %s feature can't tell yet whether to send "
                'it again (%s)',
                first.batch,
                first.feature,
                decision.reason,
            )
            return _Settled.PENDING
        if decision.verdict is Verdict.GIVE_UP:
            reason = decision.reason or 'not-wanted'
            return await self._give_up(
                first, reason, f'its feature no longer wants it ({reason})', alert=False
            )
        if self._any_expired(records):
            return await self._lose(channel, first)
        return await self._resend(channel, first, first.payload, config)

    async def _lose(self, channel: PostChannel, first: DeliveryRecord) -> _Settled:
        """Give up a post that never arrived and can't be sent again: its
        message was not stored, or it expired.
        """
        await self._skip(
            first,
            'lost',
            'A KCPC %s post (batch %s) never arrived in channel %d of guild %d, '
            'and %s, so it was given up.',
            first.feature,
            first.batch,
            channel.id,
            first.guild_id,
            'its message was not stored' if first.payload is None else 'it expired',
        )
        return _Settled.LOST

    async def _resend(
        self,
        channel: PostChannel,
        record: DeliveryRecord,
        message: OutgoingMessage,
        config: FeatureSettings,
    ) -> _Settled:
        """Send the post again under its batch, mentioning the current role."""
        role = self._mention_role(channel, record.feature, config, message)
        try:
            result = await self._send(
                channel, record.feature, record.batch, message, role
            )
        except Exception as exc:
            # Such as a confirm that failed after the post was made. One that
            # failed before is released by then, so is not given up anyway.
            raise _PostMayExist from exc
        return _RESEND_SETTLED[result.outcome]

    async def _expire(self, record: DeliveryRecord, why: str) -> _Settled:
        """Give up a post that expired before KCPC could check it."""
        return await self._give_up(
            record,
            'expired',
            f'it expired before KCPC could check whether it arrived: {why}',
            alert=True,
        )

    async def _give_up(
        self, record: DeliveryRecord, reason: str, why: str, *, alert: bool
    ) -> _Settled:
        """Mark ``record``'s batch skipped for ``reason``, never to be sent
        again. ``alert``: admins hear of it (a post that may be missing);
        otherwise, as for a post its feature no longer wants, it is logged.
        """
        msg = 'A KCPC %s post (batch %s) in channel %s of guild %d was given up: %s.'
        args = (record.feature, record.batch, record.channel_id, record.guild_id, why)
        if not await self._ledger.mark_skipped(record.batch, reason):
            # Settled already, or forgotten as it couldn't be sent: nothing
            # was given up, so admins need not hear of it.
            logger.info(
                'KCPC batch %s was no longer claimed, so it was not given up (%s).',
                record.batch,
                reason,
            )
            return _Settled.ELSEWHERE
        if alert:
            self._alert((record.guild_id, record.channel_id, reason), msg, *args)
        else:
            logger.info(msg, *args)
        return _Settled.LOST

    async def _skip(
        self, record: DeliveryRecord, reason: str, msg: str, *args: object
    ) -> None:
        """Mark ``record``'s batch skipped for ``reason``, and alert admins."""
        await self._ledger.mark_skipped(record.batch, reason)
        self._alert((record.guild_id, record.channel_id, reason), msg, *args)

    def _alert(
        self,
        key: Hashable,
        msg: str,
        *args: object,
        level: int = logging.WARNING,
        exc_info: BaseException | None = None,
    ) -> None:
        """Log for admins, at most once per ``key`` per alert interval.

        WARNING and above reach the Discord log channel, so repeats within the
        interval are logged at INFO instead, without a traceback.
        """
        if self._alerts.allow(key):
            logger.log(level, msg, *args, exc_info=exc_info)
        else:
            logger.info(msg, *args)


# Why a post of a feature that is off is given up, and what the log says.
_OFF_TEXT = {
    'disabled': 'its feature was turned off',
    'no-channel': 'its feature has no channel any more',
    'unlisted': 'ALLOWED_GUILD_IDS leaves its guild out',
}


def _off_reason(config: FeatureSettings) -> str | None:
    """'disabled' or 'no-channel' if the feature can't post now; else None."""
    if not config.enabled:
        return 'disabled'
    if config.channel_id is None:
        return 'no-channel'
    return None


def missing_post_permissions(channel: PostChannel) -> list[str]:
    """The permissions the bot lacks in ``channel`` to post there.

    Names are ``discord.Permissions`` attributes. Read Message History is
    needed too, for the reconciler to find the bot's posts.
    """
    required = (
        _THREAD_POST_PERMISSIONS
        if isinstance(channel, discord.Thread)
        else _POST_PERMISSIONS
    )
    return discord_common.missing_permissions(channel, channel.guild.me, required)


def can_ping_role(channel: PostChannel, role: discord.Role) -> bool:
    """Whether the bot mentioning ``role`` in ``channel`` notifies its members.

    Discord only notifies a role that is mentionable, or when the sender has
    Mention @everyone, @here and All Roles in that channel, after the
    channel's permission overwrites. Otherwise the mention is shown, silently.
    """
    return (
        role.mentionable or channel.permissions_for(channel.guild.me).mention_everyone
    )


def _nonce(channel_id: int, batch: str) -> str:
    """The nonce of every send of ``batch`` to the channel.

    discord.py asks Discord to enforce a nonce: a send that repeats one Discord
    created in the last few minutes gets that message back instead of a new
    post. discord.py's own retries of a 5xx rely on this, and one nonce per
    batch extends it to the reconciler's resends. The channel is part of it,
    so batches with the same marker in different channels never share one.
    """
    text = f'{channel_id}:{batch}'.encode()
    return hashlib.sha1(text, usedforsecurity=False).hexdigest()[:_NONCE_LENGTH]


def _scope(deliveries: Sequence[Delivery]) -> tuple[int, str]:
    """The one guild and feature that all ``deliveries`` are for."""
    scopes = {(delivery.guild_id, delivery.feature) for delivery in deliveries}
    if len(scopes) != 1:
        raise ValueError(
            'A post needs deliveries for exactly one guild and feature, '
            f'not {sorted(scopes)}'
        )
    (scope,) = scopes
    return scope


def _content(text: str | None, role: discord.Role | None) -> str | None:
    """The role mention and ``text``, joined by a space; None if both are absent."""
    parts = [part for part in (role.mention if role else None, text) if part]
    return ' '.join(parts) or None


def _allowed_mentions(role: discord.Role | None) -> discord.AllowedMentions:
    # Only the feature's role may be pinged: never @everyone, nor a user or
    # another role that the text happens to mention.
    return discord.AllowedMentions(
        everyone=False, users=False, roles=[role] if role else False
    )


class _Throttle:
    """Lets each key through at most once per interval of clock time."""

    def __init__(self, clock: Clock, interval: timedelta) -> None:
        self._clock = clock
        self._interval = interval
        self._last: dict[Hashable, datetime] = {}

    def allow(self, key: Hashable) -> bool:
        now = self._clock.now()
        last = self._last.get(key)
        if last is not None and now - last < self._interval:
            return False
        self._last[key] = now
        return True
