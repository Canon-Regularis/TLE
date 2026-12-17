"""The running KCPC services: one typed container, attached to the bot as ``bot.kcpc``.

``tle.kcpc.bootstrap`` builds it at startup; cogs reach it through
``KcpcCog.services``, which uses ``get_services``.
"""

import logging
from dataclasses import dataclass, field

from tle.config import Settings
from tle.kcpc.bot.publisher import DiscordPublisher
from tle.kcpc.core.clock import Clock
from tle.kcpc.core.db import Database
from tle.kcpc.core.errors import KcpcDisabledError
from tle.kcpc.core.handles import HandleRegistry
from tle.kcpc.core.http import HttpClient
from tle.kcpc.core.ledger import DeliveryLedger
from tle.kcpc.core.publishing import ResendChecks
from tle.kcpc.core.reminders import ReminderEngine
from tle.kcpc.core.scheduler import Scheduler
from tle.kcpc.core.settings import FeatureRegistry, GuildSettingsRepo
from tle.util.shutdown import Step, run_steps

logger = logging.getLogger(__name__)

# The time closing the HTTP client has, which closes only a session and a
# resolver. It is less than STEP_TIME_LIMIT so that KCPC's steps together
# take less than the time the bot gives KCPC to shut down (see tle.__main__):
# the database, closed last, still has all of its time.
HTTP_CLOSE_TIME_LIMIT = 4.0


@dataclass
class KcpcServices:
    """What KCPC's features run on, built once at startup.

    Features post only through ``publisher``, never through a
    ``DiscordPublisher`` of their own: the reconcile job uses this one, and a
    publisher knows which posts are still on their way, and so must not be sent
    again, only among its own sends. Call ``publisher.publish`` outside any
    ``db.transaction()``, so that its claim is committed before the post is
    sent (see ``tle.kcpc.core.ledger``).

    A feature that reminds members of upcoming occurrences registers a source
    with ``reminders``, which posts through ``publisher`` every minute. A
    feature that keeps members' handles on a platform registers a source with
    ``handles``, through which the other features read them.

    A feature that posts through ``publisher`` itself registers a check in
    ``resend_checks``, which the publisher asks before sending a post again
    whose first send may not have arrived; a post without one is never sent
    again. ``reminders`` registers its sources' checks itself.
    """

    settings: Settings
    clock: Clock
    db: Database
    http: HttpClient
    features: FeatureRegistry
    guild_settings: GuildSettingsRepo
    ledger: DeliveryLedger
    publisher: DiscordPublisher
    reminders: ReminderEngine
    scheduler: Scheduler
    # Empty until the features that keep handles load.
    handles: HandleRegistry = field(default_factory=HandleRegistry)
    # The publisher's, filled as the features load (see ResendChecks).
    resend_checks: ResendChecks = field(default_factory=ResendChecks)

    async def shutdown(self) -> bool:
        """Stop the jobs, then close the HTTP client, then the database; whether
        every step finished.

        Jobs go first because they use the other two. A step that fails, or
        runs out of time (see ``run_steps``), is logged and the later steps
        still run. Idempotent.
        """
        return await run_steps(
            self._shutdown_steps(), logger=logger, what='KCPC shutdown'
        )

    def _shutdown_steps(self) -> tuple[Step, ...]:
        return (
            Step('stop the scheduler', self.scheduler.stop),
            Step('close the HTTP client', self.http.close, HTTP_CLOSE_TIME_LIMIT),
            Step('close the database', self.db.close),
        )


def get_services(bot: object) -> KcpcServices:
    """The bot's KCPC services; ``KcpcDisabledError`` if they are not running.

    They are not running when the bot was started with ``--nodb``, when every
    KCPC extension is disabled, or when they failed to start.
    """
    services = getattr(bot, 'kcpc', None)
    if not isinstance(services, KcpcServices):
        raise KcpcDisabledError()
    return services
