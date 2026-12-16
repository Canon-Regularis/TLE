"""Fakes shared by the KCPC tests."""

import itertools
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from tle.kcpc.core.clock import Clock
from tle.kcpc.core.ledger import Delivery, DeliveryLedger
from tle.kcpc.core.messages import OutgoingMessage
from tle.kcpc.core.publishing import PublishOutcome, PublishResult
from tle.kcpc.core.settings import GuildSettingsRepo

# Real snowflakes are 64-bit, beyond SQLite's REAL precision, so use big ones.
FIRST_MESSAGE_ID = 1_300_000_000_000_000_001

# The outcomes that FakePublisher.fail_next can stage, besides an exception.
_FAILURE_OUTCOMES = (PublishOutcome.PENDING, PublishOutcome.SKIPPED)
# The reason FakePublisher.undeliverable_next gives unless told another: the
# guild's channels aren't known yet, as just after the bot reconnects.
GUILD_UNAVAILABLE = 'guild-unavailable'


@dataclass(frozen=True)
class Post:
    """A message that ``FakePublisher`` posted, for the deliveries it claimed."""

    deliveries: tuple[Delivery, ...]
    message: OutgoingMessage
    message_id: int

    @property
    def keys(self) -> tuple[str, ...]:
        return tuple(delivery.key for delivery in self.deliveries)


class FakePublisher:
    """A ``Publisher`` that posts by appending to ``posts``, on a real ledger.

    It does what ``DiscordPublisher`` does with a working channel. It raises
    ``RuntimeError`` inside a database transaction, and ``ValueError`` unless
    the deliveries share one guild and feature. It returns NOT_CONFIGURED,
    recording nothing, while the feature is disabled or has no channel. Given
    a ``clock``, a post with a delivery whose ``expires_at`` has passed is
    never sent: each new delivery is recorded as skipped ('expired'), and it
    returns SKIPPED, or ALREADY_HANDLED if none is new. (Without one, tests
    may replay past slots with the clock where it is.) Otherwise it
    claims the deliveries, returning ALREADY_HANDLED if none is new, records
    the post, confirms it in the ledger and returns SENT. ``fail_next`` makes
    posts fail instead, and ``undeliverable_next`` makes them UNDELIVERABLE.
    """

    def __init__(
        self,
        guild_settings: GuildSettingsRepo,
        ledger: DeliveryLedger,
        *,
        clock: Clock | None = None,
    ) -> None:
        self.posts: list[Post] = []
        self._settings = guild_settings
        self._ledger = ledger
        self.clock = clock
        self._failures: deque[PublishOutcome | Exception] = deque()
        self._undeliverable: deque[str] = deque()
        self._message_ids = itertools.count(FIRST_MESSAGE_ID)

    def fail_next(self, *failures: PublishOutcome | Exception) -> None:
        """Make the next posts that claim deliveries fail, one each, in order.

        - PENDING: the batch stays claimed, as when a send times out.
        - SKIPPED: the batch is marked skipped, as when Discord refuses it.
        - An exception: the claim is released and the exception raised, as when
          a post can't be built.

        A publish that claims nothing (the feature is not configured, or every
        key is handled) leaves them for the next.
        """
        for failure in failures:
            if isinstance(failure, PublishOutcome) and failure not in _FAILURE_OUTCOMES:
                raise ValueError(f'FakePublisher cannot fail with {failure}')
        self._failures.extend(failures)

    def undeliverable_next(
        self, count: int = 1, *, reason: str = GUILD_UNAVAILABLE
    ) -> None:
        """Make the next ``count`` posts for a configured feature UNDELIVERABLE.

        Each returns ``reason`` before claiming anything, as DiscordPublisher
        does while a guild is unavailable ('guild-unavailable') or when its
        channel is gone ('channel-missing'). So nothing is recorded, and the
        same deliveries can be posted later. Every key being handled already
        doesn't stop it: the channel is checked before the claim.
        """
        self._undeliverable.extend([reason] * count)

    async def publish(
        self, deliveries: Sequence[Delivery], message: OutgoingMessage
    ) -> PublishResult:
        self._ledger.require_outside_transaction()
        guild_id, feature = _scope(deliveries)
        config = await self._settings.get(guild_id, feature)
        if not config.enabled:
            return PublishResult(PublishOutcome.NOT_CONFIGURED, reason='disabled')
        if config.channel_id is None:
            return PublishResult(PublishOutcome.NOT_CONFIGURED, reason='no-channel')
        if self._undeliverable:
            reason = self._undeliverable.popleft()
            return PublishResult(PublishOutcome.UNDELIVERABLE, reason=reason)
        now = None if self.clock is None else self.clock.now()
        if now is not None and any(
            d.expires_at is not None and d.expires_at <= now for d in deliveries
        ):
            recorded = [
                delivery.key
                for delivery in deliveries
                if await self._ledger.record_skip(delivery, 'expired')
            ]
            if not recorded:
                return PublishResult(PublishOutcome.ALREADY_HANDLED)
            return PublishResult(
                PublishOutcome.SKIPPED, reason='expired', keys=tuple(recorded)
            )
        claimed, batch = await self._ledger.claim(
            deliveries, channel_id=config.channel_id, message=message
        )
        if batch is None:
            return PublishResult(PublishOutcome.ALREADY_HANDLED)
        keys = tuple(delivery.key for delivery in claimed)
        failure = self._failures.popleft() if self._failures else None
        if isinstance(failure, Exception):
            await self._ledger.release(batch)
            raise failure
        if failure is PublishOutcome.PENDING:
            return PublishResult(PublishOutcome.PENDING, reason='timeout', keys=keys)
        if failure is PublishOutcome.SKIPPED:
            await self._ledger.mark_skipped(batch, 'discord-403')
            return PublishResult(
                PublishOutcome.SKIPPED, reason='discord-403', keys=keys
            )
        message_id = next(self._message_ids)
        self.posts.append(Post(tuple(claimed), message, message_id))
        await self._ledger.confirm(batch, message_id)
        return PublishResult(PublishOutcome.SENT, message_id=message_id, keys=keys)


def _scope(deliveries: Sequence[Delivery]) -> tuple[int, str]:
    """The one guild and feature of ``deliveries``, as DiscordPublisher insists."""
    scopes = {(delivery.guild_id, delivery.feature) for delivery in deliveries}
    if len(scopes) != 1:
        raise ValueError(
            'A post needs deliveries for exactly one guild and feature, '
            f'not {sorted(scopes)}'
        )
    (scope,) = scopes
    return scope
