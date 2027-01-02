"""Each server's contest settings: the platforms it follows, its reminders and
its results posts.
"""

from collections.abc import Callable
from dataclasses import dataclass

from tle.kcpc.core.reminders import ReminderEngine
from tle.kcpc.core.settings import FeatureSettings, FeatureSpec, GuildSettingsRepo

CONTESTS = 'contests'
CODEFORCES = 'codeforces'
# The platform of contests that admins add by hand, which no site lists.
MANUAL = 'manual'
# Every platform a server can follow, in the order they are shown. CodeChef,
# LeetCode and TopCoder contests come from clist.by, so only once its
# credentials are set.
PLATFORMS = (
    CODEFORCES,
    'atcoder',
    'codechef',
    'leetcode',
    'topcoder',
    'icpc',
    MANUAL,
)


@dataclass(frozen=True)
class ContestSettings(FeatureSettings):
    """A server's contest settings.

    ``platforms`` are the platforms whose contests the server follows, from
    ``PLATFORMS``. ``reminder_minutes`` says how long before each contest
    starts to remind members, in minutes, and ``start_posts`` whether to post
    again when it starts. ``results_posts`` says whether to post members'
    rating changes after each Codeforces and AtCoder contest (see
    ``results``).
    """

    platforms: tuple[str, ...] = PLATFORMS
    reminder_minutes: tuple[int, ...] = (60,)
    start_posts: bool = False
    results_posts: bool = True


SPEC = FeatureSpec(
    CONTESTS,
    'Contests',
    'Contest reminders: Codeforces, AtCoder, CodeChef, LeetCode, TopCoder, ICPC '
    'and club contests',
    ContestSettings,
)


def contest_settings(settings: FeatureSettings) -> ContestSettings:
    """``settings`` as the contests feature's own, else ``TypeError``.

    They always are once its spec is registered, as ``tle.kcpc.bootstrap``
    does before anything reads them.
    """
    if not isinstance(settings, ContestSettings):
        raise TypeError(f'Expected ContestSettings, got {type(settings).__name__}')
    return settings


async def reminds_of_codeforces(
    reminders: ReminderEngine,
    guild_settings: GuildSettingsRepo,
    can_post: Callable[[int, int], bool],
    guild_id: int,
) -> bool:
    """Whether KCPC's contest reminders post Codeforces rounds in the guild: the
    contests feature reminds (its cog registered its source with
    ``reminders``), the guild's contest settings are enabled, have a channel
    and follow Codeforces, their policy posts something (a reminder time it
    keeps, or start posts), and ``can_post(guild_id, channel_id)`` (the
    publisher's ``can_post``) says a post there would go out.

    TLE's own Codeforces reminders step back where this holds as each is due,
    so that members get one post for each round. Where KCPC's channel is gone,
    or the bot lacks a permission there, at that time, TLE's are sent.
    """
    settings = contest_settings(await guild_settings.get(guild_id, CONTESTS))
    if not (
        settings.enabled
        and settings.channel_id is not None
        and CODEFORCES in settings.platforms
    ):
        return False
    policy = reminders.policy_for(CONTESTS, settings)
    if policy is None or not (policy.offsets or policy.announce_start):
        return False
    return can_post(guild_id, settings.channel_id)
