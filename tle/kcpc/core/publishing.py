"""The contract between features that post and the Discord layer that sends.

A feature describes a post as ``Delivery`` rows plus an ``OutgoingMessage`` and
hands them to a ``Publisher``. ``tle.kcpc.bot.publisher.DiscordPublisher`` is the
real one; tests use fakes. ``ledger`` explains how deliveries are recorded.

A post whose send may not have arrived is resent only if its feature still
wants it: each feature that posts registers a ``ResendCheck`` in the shared
``ResendChecks``, under its name and its keys' prefix (see ``key_prefix``).
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, TypeAlias

from tle.kcpc.core.ledger import Delivery, DeliveryRecord
from tle.kcpc.core.messages import OutgoingMessage
from tle.kcpc.core.settings import FeatureSettings


class PublishOutcome(str, Enum):
    """What happened to a post.

    - SENT: posted now.
    - ALREADY_HANDLED: every key was already in the ledger; nothing was sent.
    - NOT_CONFIGURED: the feature is disabled or has no channel, or
      ALLOWED_GUILD_IDS leaves the guild out (reason 'unlisted'); nothing
      recorded.
    - UNDELIVERABLE: the channel is missing or the bot lacks permission there;
      nothing recorded, and admins are alerted. Also returned, without an
      alert, while Discord hasn't sent the guild's channels (reason
      'guild-unavailable', e.g. just after the bot reconnects): try again later.
    - SKIPPED: claimed, then Discord refused it (403, 404 or another 4xx);
      recorded as skipped. Also returned, with reason 'expired', for a post
      whose ``expires_at`` has passed: recorded as skipped, never sent.
    - PENDING: claimed, but the outcome is unknown (a timeout, a 5xx, or an
      unexpected error once the send began); the reconciler resolves it, as it
      does for a publish cancelled mid-send.
    """

    SENT = 'sent'
    ALREADY_HANDLED = 'already_handled'
    NOT_CONFIGURED = 'not_configured'
    UNDELIVERABLE = 'undeliverable'
    SKIPPED = 'skipped'
    PENDING = 'pending'


@dataclass(frozen=True)
class PublishResult:
    """The outcome of one ``publish`` call; ``keys`` are the keys it claimed."""

    outcome: PublishOutcome
    message_id: int | None = None
    reason: str | None = None
    keys: tuple[str, ...] = ()


class Publisher(Protocol):
    async def publish(
        self, deliveries: Sequence[Delivery], message: OutgoingMessage
    ) -> PublishResult:
        """Post ``message`` at most once for ``deliveries`` (one guild and feature).

        Call it outside any database transaction. The deliveries are claimed,
        and the claim committed, before the message is sent; inside a caller's
        transaction, a rollback, a cancellation or a crash after the send would
        undo the claim, and the post would go out again. So record a feature's
        own state in a transaction before or after publishing, never around it.
        ``DiscordPublisher`` raises ``RuntimeError`` inside a transaction; a
        fake can check ``Database.in_transaction()`` to do the same.
        """
        ...


class Verdict(str, Enum):
    """What a feature says of a post that may not have arrived."""

    RESEND = 'resend'  # still wanted as it was: send it again
    GIVE_UP = 'give-up'  # no longer wanted, or out of date: never send it
    WAIT = 'wait'  # the feature can't tell yet: ask again later


@dataclass(frozen=True)
class ResendDecision:
    """A ``Verdict``, and why: the reason a post given up is recorded with."""

    verdict: Verdict
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.verdict is Verdict.GIVE_UP and not self.reason:
            raise ValueError('A post given up needs a reason')


RESEND = ResendDecision(Verdict.RESEND)


def give_up(reason: str) -> ResendDecision:
    return ResendDecision(Verdict.GIVE_UP, reason)


def wait(reason: str) -> ResendDecision:
    return ResendDecision(Verdict.WAIT, reason)


# Whether a batch whose post wasn't found in its channel may be sent again:
# asked only while its feature is on and it hasn't expired, with the feature's
# settings as they are now. The records are the batch's, one per delivery.
ResendCheck: TypeAlias = Callable[
    [Sequence[DeliveryRecord], FeatureSettings], Awaitable[ResendDecision]
]


async def always_resend(
    records: Sequence[DeliveryRecord], settings: FeatureSettings
) -> ResendDecision:
    """For posts that nothing can change once claimed."""
    return RESEND


def key_prefix(key: str) -> str:
    """The prefix of a delivery key: the part before its first colon, which
    names what made it, such as 'remind' or 'results'.
    """
    return key.partition(':')[0]


class ResendChecks:
    """Each feature's ``ResendCheck``, by feature and key prefix: one feature
    can make posts of several kinds, such as contest reminders and results.
    """

    def __init__(self) -> None:
        self._checks: dict[tuple[str, str], ResendCheck] = {}

    def register(self, feature: str, prefix: str, check: ResendCheck) -> None:
        """``ValueError`` if the feature has a check for that prefix already."""
        if (feature, prefix) in self._checks:
            raise ValueError(
                f'A resend check for {feature!r} posts {prefix!r} is already registered'
            )
        self._checks[feature, prefix] = check

    def unregister(self, feature: str, prefix: str) -> None:
        """Remove the check; one that isn't registered is ignored."""
        self._checks.pop((feature, prefix), None)

    def check_for(self, record: DeliveryRecord) -> ResendCheck | None:
        """The check for the batch ``record`` is in; None if none is
        registered, as when its feature's extension isn't loaded.
        """
        return self._checks.get((record.feature, key_prefix(record.key)))
