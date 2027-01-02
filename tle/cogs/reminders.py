import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypeAlias

import aiohttp
import discord
from discord.ext import commands

from tle.util import (
    bot_roles,
    codeforces_api as cf,
    codeforces_common as cf_common,
    contest_format,
    db,
    discord_common,
    events,
    hybrid,
)
from tle.util.context import NOT_A_MEMBER_TEXT, GuildContext
from tle.util.standings import ContestCogError

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

# The waits between the tries of a contest reminder that Discord didn't take:
# from 30 seconds, doubling up to 4 minutes, until the contest starts.
_REMINDER_FIRST_RETRY = 30  # seconds
_REMINDER_LONGEST_RETRY = 4 * 60  # seconds
# What the bot needs in a reminder channel to post a reminder.
_REMINDER_PERMISSIONS = ('view_channel', 'send_messages', 'embed_links')
# Failures after which a send may or may not have reached Discord.
_NETWORK_ERRORS = (asyncio.TimeoutError, aiohttp.ClientError, OSError)
_NONCE_LENGTH = 25  # the longest nonce Discord accepts
# How reminders wait: tests replace it.
_sleep = asyncio.sleep
# What a try of a reminder says when it can't be sent, which is warned of.
_NOT_SENT = 'not sent'

NO_REMINDERS_TEXT = "Contest reminders aren't set up in this server."
REMINDER_CHANNEL_GONE_TEXT = (
    'The channel for contest reminders no longer exists. Ask an admin to set '
    'reminders up again.'
)
REMINDER_ROLE_GONE_TEXT = (
    'The role that contest reminders ping no longer exists. Ask an admin to set '
    'reminders up again.'
)
# The reminder role is one that members give themselves, so the bot refuses
# roles that it must not hand out (see discord_common.self_assignable_problem)
# and Codeforces ranks' roles (bot_roles.purpose_problem), and
# takes it away only if that can't raise their rights (self_removable_problem).
UNSUITABLE_REMINDER_ROLE_TEXT = (
    "That role can't be the reminder role: {problem}. Members give it to "
    'themselves with `/remind on`, so choose a role just for pings.'
)
UNASSIGNABLE_REMINDER_ROLE_TEXT = (
    "I can't change who has the reminder role: {problem}. Ask an admin to "
    'choose a role just for pings.'
)

# The furthest before a contest that a reminder goes: 30 days, in minutes.
# Much more would not fit the float that schedules it.
MAX_REMINDER_MINUTES = 30 * 24 * 60
# The most reminders before each contest, so that ;remind settings lists them
# all in one field.
MAX_REMINDER_TIMES = 10
REMINDER_TIMES_TEXT = (
    f'Give from 1 to {MAX_REMINDER_TIMES} times to post reminders, each a number '
    f'of minutes from 1 to {MAX_REMINDER_MINUTES} (30 days).'
)
REPEATED_REMINDER_TIMES_TEXT = (
    'Give each time once: {times} {verb} given more than once.'
)
# ;remind settings' times, and its line when none stored can be posted.
REMINDER_TIMES_FIELD = '{times} minutes before each contest'
NO_POSTABLE_REMINDER_TIMES_TEXT = (
    'None that can be posted. Set them again with `;remind here`.'
)
# What /remind on adds there: members hear which pings reach them.
KCPC_REMINDS_ON_TEXT = (
    "KCPC's contest reminders post Codeforces rounds in this server, so these "
    "aren't sent. If KCPC's posts ping a role, `/notify contests on` gives it "
    'to you.'
)
# What ;remind settings and ;remind here add where KCPC's contest reminders
# post Codeforces rounds, so that these step back (see
# _kcpc_reminds_of_codeforces).
KCPC_REMINDS_TEXT = (
    "KCPC's contest reminders post Codeforces rounds in this server, so these "
    "aren't sent. To send these instead, stop KCPC following Codeforces with "
    '`/kcpc contests platforms`, which also stops its Codeforces results posts.'
)


# A contest reminder: its channel, its role, the start of its contests, how
# long before it, and the contests' ids.
_ReminderKey: TypeAlias = tuple[int, int, int, int, tuple[int, ...]]


def _before_text(before_secs: int) -> str:
    """How long ``before_secs`` is, as in '1 hr 30 mins'."""
    values = cf_common.time_format(before_secs)

    def make(value: int, label: str) -> str:
        tmp = f'{value} {label}'
        return tmp if value == 1 else tmp + 's'

    labels = 'day hr min sec'.split()
    return ' '.join(
        make(value, label)
        for label, value in zip(labels, values, strict=False)
        if value > 0
    )


def _reminder_embed(contests: list[Any], before_secs: int) -> discord.Embed:
    embed = discord_common.cf_color_embed(
        description=f'About to start in {_before_text(before_secs)}'
    )
    for name, value in contest_format.embed_fields(contests):
        embed.add_field(name=name, value=value)
    return embed


def _time_left(start_time: int, before_secs: int) -> int:
    """How long before ``start_time`` a reminder posted now says it is: its
    own time, unless it is late, as after a retry; then the whole minutes
    left, at least one.
    """
    left = 60 * max(1, round((start_time - time.time()) / 60))
    return min(before_secs, left)


def _short(text: str, limit: int = 200) -> str:
    """``text``, cut to ``limit`` characters: an error's body can be a page."""
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + '\N{HORIZONTAL ELLIPSIS}'


def _reminder_nonce(key: _ReminderKey) -> str:
    """The nonce of every try of one reminder: Discord drops a repeat of a nonce
    that it got in the last few minutes, so a retry after a send that did land
    doesn't post twice.
    """
    channel_id, _, start_time, before_secs, _ = key
    text = f'remind:{channel_id}:{start_time}:{before_secs}'.encode()
    return hashlib.sha1(text, usedforsecurity=False).hexdigest()[:_NONCE_LENGTH]


def _channel_text(channel: Any) -> str:
    return f'#{channel.name} ({channel.id})'


def _unpingable_text(role: discord.Role, channel: Any) -> str:
    return (
        f"their role @{role.name} ({role.id}) can't be pinged in "
        f"{_channel_text(channel)}: it isn't mentionable, and the bot lacks "
        'Mention @everyone, @here and All Roles there. Allow anyone to mention it'
    )


# How far what is wrong with a server's reminders stops them: not at all (a role
# that can't be pinged), from being sent (a permission missing, which an admin
# may give before the time), or for good (their channel or role is gone).
_SENDABLE, _UNSENDABLE, _STOPPED = range(3)


def _channel_and_role(
    guild: discord.Guild, settings: db.ReminderSettings
) -> tuple[Any, discord.Role | None]:
    """The channel and role of ``guild``'s reminder ``settings``, each None if
    it is gone, or if a row kept from before migration 11 has none.
    """
    channel = (
        None if settings.channel_id is None else guild.get_channel(settings.channel_id)
    )
    role = None if settings.role_id is None else guild.get_role(settings.role_id)
    return channel, role


def _postable(minutes: int) -> bool:
    """Whether a reminder can be posted ``minutes`` before a contest."""
    return 0 < minutes <= MAX_REMINDER_MINUTES


def _before_minutes(settings: db.ReminderSettings) -> list[int]:
    """How many minutes before a contest each reminder comes, each once;
    none if a row kept from before migration 11 has no times. A time stored
    before ;remind here refused it, too far ahead to schedule, is left out.
    """
    if settings.before is None:
        return []
    minutes: list[int] = json.loads(settings.before)
    return list(dict.fromkeys(filter(_postable, minutes)))


def _times_field(minutes: Sequence[int]) -> str:
    """``minutes`` as ;remind settings lists them, as many as fit in one
    field and then how many more, as a row may hold many stored before
    ;remind here limited them.
    """
    if not minutes:
        return NO_POSTABLE_REMINDER_TIMES_TEXT
    whole = REMINDER_TIMES_FIELD.format(times=', '.join(map(str, minutes)))
    if len(whole) <= discord_common.FIELD_LIMIT:
        return whole
    # Room kept for the widest count of those left out.
    more = f', …and {len(minutes)} more'
    room = discord_common.FIELD_LIMIT - len(REMINDER_TIMES_FIELD.format(times=more))
    shown: list[str] = []
    size = 0
    for mins in minutes:
        added = len(str(mins)) + (2 if shown else 0)
        if size + added > room:
            break
        shown.append(str(mins))
        size += added
    times = f'{", ".join(shown)}, …and {len(minutes) - len(shown)} more'
    return REMINDER_TIMES_FIELD.format(times=times)


def _reminder_problems(
    guild: discord.Guild, channel: Any, role: discord.Role | None
) -> tuple[list[str], int]:
    """What is wrong with the reminders of ``guild``, which post in ``channel``
    and ping ``role`` (each None if gone), and how far it stops them.
    """
    again = 'Set them up again with ;remind here'
    problems = []
    if channel is None:
        problems.append(f'their channel is gone, so they stopped. {again}')
    elif not isinstance(channel, discord.abc.Messageable):
        problems.append(
            f"their channel {_channel_text(channel)} can't take posts, so they "
            f'stopped. {again}'
        )
    if role is None:
        problems.append(f'their role is gone, so they stopped. {again}')
    if problems:
        return problems, _STOPPED
    assert role is not None
    missing = discord_common.missing_permissions(
        channel, guild.me, _REMINDER_PERMISSIONS
    )
    if missing:
        problems.append(
            f'the bot lacks {discord_common.permission_names(missing)} in '
            f'{_channel_text(channel)}, so they fail until it has them'
        )
    level = _UNSENDABLE if missing else _SENDABLE
    # Discord notifies a role's members only if it is mentionable, or if the
    # bot may mention every role there.
    if not (role.mentionable or channel.permissions_for(guild.me).mention_everyone):
        problems.append(_unpingable_text(role, channel))
    return problems, level


class Reminders(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot

        # The contests at each start time to come, which reminders are for.
        self.start_time_map: defaultdict[int, list[Any]] = defaultdict(list)
        # Each server's reminders, by what they are: a refresh keeps those
        # still wanted.
        self.task_map: defaultdict[int, dict[_ReminderKey, asyncio.Task[bool]]] = (
            defaultdict(dict)
        )
        # The reminders being sent now: a refresh leaves them to finish.
        self._sending_reminders: set[asyncio.Task[bool]] = set()
        # The send that each reminder handed over to waits for.
        self._reminder_after: dict[asyncio.Task[bool], asyncio.Task[bool]] = {}
        # The problems with each server's reminders warned of, each once
        # until it is gone.
        self._reminder_problems: dict[int, set[str]] = {}

        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)
        # Where the contest list's refreshes come from, once loaded; none
        # without TLE's caches, as in tests.
        self._event_sys: events.EventSystem | None = None

    async def cog_load(self) -> None:
        # The caches start before the cogs load, and may have refreshed
        # already: the start times known now, then each refresh from now on.
        self._load_start_times()
        self._event_sys = getattr(self.bot, 'event_sys', None)
        if self._event_sys is not None:
            self._event_sys.add_listener(self._on_contest_list_refresh)

    async def cog_unload(self) -> None:
        if self._event_sys is not None:
            with contextlib.suppress(events.ListenerNotRegistered):
                self._event_sys.remove_listener(self._on_contest_list_refresh)
            self._event_sys = None
        for reminders in self.task_map.values():
            for task in reminders.values():
                task.cancel()
        self.task_map.clear()
        for task in self._sending_reminders:
            task.cancel()
        self._sending_reminders.clear()
        self._reminder_after.clear()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # The servers are known once the bot is ready: their reminders.
        await self._reschedule_all_tasks()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        # The bot left the server, or it was deleted: its reminders stop. (An
        # outage makes it unavailable, which is not this.)
        self._forget_guild(guild.id)

    def _forget_guild(self, guild_id: int) -> None:
        """Stop the reminders of a server the bot is no longer in."""
        for task in self.task_map.pop(guild_id, {}).values():
            if task not in self._sending_reminders:
                task.cancel()
        self._reminder_problems.pop(guild_id, None)

    @events.listener_spec(
        name='ReminderContestListRefreshListener',
        event_cls=events.ContestListRefresh,
        with_lock=True,
    )
    async def _on_contest_list_refresh(self, _: events.ContestListRefresh) -> None:
        if self._load_start_times():
            await self._reschedule_all_tasks()

    def _load_start_times(self) -> bool:
        """Read the start times reminders are for from the contest cache's
        future contests; whether there were any contests. A cache that never
        loaded leaves them as they were.
        """
        cf_cache = getattr(self.bot, 'cf_cache', None)
        if cf_cache is None or not cf_cache.contest_cache.contests:
            return False
        self.start_time_map.clear()
        for contest in cf_cache.contest_cache.get_contests_in_phase('BEFORE'):
            if not cf_common.is_nonstandard_contest(contest):
                # Exclude non-standard contests from reminders.
                self.start_time_map[contest.startTimeSeconds].append(contest)
        return True

    async def _reschedule_all_tasks(self) -> None:
        # A server left while the bot was disconnected sends no guild_remove.
        present = {guild.id for guild in self.bot.guilds}
        for guild_id in set(self.task_map) | set(self._reminder_problems):
            if guild_id not in present:
                self._forget_guild(guild_id)
        for guild in self.bot.guilds:
            try:
                await self._reschedule_tasks(guild.id)
            except Exception:
                # One server's problem doesn't keep the others' reminders.
                self.logger.warning(
                    f'Contest reminders of server {guild.name} ({guild.id}) not '
                    'planned',
                    exc_info=True,
                )

    async def _reschedule_tasks(self, guild_id: int) -> None:
        # The settings first: from the changes to the tasks on, nothing awaits,
        # so two callers at once (the bot ready, and a refresh) can't both add
        # a set of reminders.
        settings = None
        # A server ALLOWED_GUILD_IDS leaves out gets no reminders, as if it had
        # none set; they are kept for if it is listed again.
        works_there = discord_common.bot_works_in(self.bot, guild_id)
        if self.start_time_map and works_there:
            with contextlib.suppress(db.DatabaseDisabledError):
                settings = await self.bot.user_db.reminders.get_reminder_settings(
                    guild_id
                )
        wanted: dict[_ReminderKey, list[Any]] = {}
        if settings is not None and self.start_time_map:
            channel_id, role_id = settings.channel_id, settings.role_id
            before = _before_minutes(settings)
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.unavailable:
                # Such as a server unavailable as the bot reconnects: the
                # reminders it has still work, until one that can see it.
                self.logger.info(
                    f"Reminders of guild {guild_id} kept: the server can't be seen now."
                )
                return
            channel, role = _channel_and_role(guild, settings)
            problems, level = _reminder_problems(guild, channel, role)
            self._report_reminder_problems(guild, problems)
            # Not stopped: both were found, so neither id is None.
            if level != _STOPPED and channel_id is not None and role_id is not None:
                for start_time, contests in self.start_time_map.items():
                    ids = tuple(contest.id for contest in contests)
                    for before_mins in before:
                        key = (channel_id, role_id, start_time, 60 * before_mins, ids)
                        wanted[key] = contests
        elif self.start_time_map or not works_there:
            # None set, or none sent there: nothing is wrong with them any more.
            self._reminder_problems.pop(guild_id, None)
        # Those still wanted are kept, so that a refresh doesn't stop one that
        # is due; one being sent finishes. One whose time has come, replaced
        # (such as by a contest added at its start), hands over to the new one
        # for the same time: that one tries at once, after the send of the
        # old one if it is being sent and only if that failed.
        now = time.time()
        reminders = self.task_map[guild_id]
        handed_over: dict[tuple[int, int], asyncio.Task[bool] | None] = {}
        for key in list(reminders):
            if key in wanted:
                continue
            task = reminders.pop(key)
            _, _, start_time, before_secs, _ = key
            if task.done():
                continue
            if task in self._sending_reminders:
                handed_over[start_time, before_secs] = task
                continue
            task.cancel()
            if now >= start_time - before_secs:
                # One still waiting for the send it took over passes that on.
                handed_over[start_time, before_secs] = self._reminder_after.get(task)
        for key, contests in wanted.items():
            if key not in reminders:
                _, _, start_time, before_secs, _ = key
                due = (start_time, before_secs) in handed_over
                after = handed_over.get((start_time, before_secs))
                task = asyncio.create_task(
                    self._send_reminder(guild_id, key, contests, due=due, after=after)
                )
                if after is not None:
                    self._reminder_after[task] = after
                    task.add_done_callback(self._forget_reminder_after)
                reminders[key] = task
        self.logger.info(f'{len(reminders)} reminders planned for guild {guild_id}')

    def _forget_reminder_after(self, task: 'asyncio.Task[bool]') -> None:
        self._reminder_after.pop(task, None)

    async def _kcpc_reminds_of_codeforces(self, guild_id: int) -> bool:
        """Whether KCPC's contest reminders post Codeforces rounds in the
        server, and can post there now, so that these step back and members
        get one post for each round. Asked as each reminder is sent, as KCPC's
        settings and channel change without telling this cog.

        False when KCPC isn't running, and when asking fails, which is logged:
        two posts are better than none.
        """
        kcpc = getattr(self.bot, 'kcpc', None)
        if kcpc is None:
            return False
        try:
            # Imported here, as KCPC is optional: a KCPC module that fails to
            # import must not stop this cog from loading.
            from tle.kcpc.features.contests.settings import reminds_of_codeforces

            return await reminds_of_codeforces(
                kcpc.reminders, kcpc.guild_settings, kcpc.publisher.can_post, guild_id
            )
        except Exception:
            self.logger.exception(
                f"Could not tell whether KCPC's contest reminders post Codeforces "
                f'rounds in server {guild_id}, so its reminders are sent'
            )
            return False

    def _report_reminder_problems(
        self, guild: discord.Guild, problems: Sequence[str]
    ) -> None:
        """Warn of each problem with the reminders of ``guild`` once, and log it
        at INFO after that, until it is gone. ``problems`` are all there are
        now, so those not among them are gone.
        """
        known = self._reminder_problems.get(guild.id, set())
        for problem in problems:
            level = logging.INFO if problem in known else logging.WARNING
            self.logger.log(
                level,
                f'Contest reminders of server {guild.name} ({guild.id}): {problem}.',
            )
        self._reminder_problems[guild.id] = set(problems)

    def _reminder_text(
        self, guild_id: int, contests: list[Any], before_secs: int
    ) -> str:
        guild = self.bot.get_guild(guild_id)
        server = str(guild_id) if guild is None else f'{guild.name} ({guild_id})'
        names = ', '.join(contest.name for contest in contests)
        return (
            f'Contest reminder {_before_text(before_secs)} before {names} in server '
            f'{server}'
        )

    async def _send_reminder(
        self,
        guild_id: int,
        key: _ReminderKey,
        contests: list[Any],
        *,
        due: bool = False,
        after: 'asyncio.Task[bool] | None' = None,
    ) -> bool:
        """Post one contest reminder at its time; whether it was sent. A send
        that Discord may not have taken is tried again until the contests
        start; whatever else stops it is warned of.

        ``due``: it replaces one whose time has come, so it tries at once,
        after the send of ``after`` (the one replaced, if it was being sent)
        and only if that failed.
        """
        # Background work, though a command may have planned it.
        cf.calls_in_background()
        _, _, start_time, before_secs, _ = key
        try:
            if after is not None:
                await asyncio.wait({after})
                if not after.cancelled() and after.result():
                    return True
            elif not due:
                delay = start_time - before_secs - time.time()
                if delay <= 0:
                    return False
                await _sleep(delay)
            return await self._send_reminder_until_start(guild_id, key, contests)
        except Exception:
            what = self._reminder_text(guild_id, contests, before_secs)
            self.logger.warning(f'{what} not sent: an unexpected error.', exc_info=True)
            return False

    async def _send_reminder_until_start(
        self, guild_id: int, key: _ReminderKey, contests: list[Any]
    ) -> bool:
        _, _, start_time, before_secs, _ = key
        wait = _REMINDER_FIRST_RETRY
        while True:
            if time.time() >= start_time:
                # Such as one that took over from a send that ended after it.
                what = self._reminder_text(guild_id, contests, before_secs)
                self.logger.warning(f'{what} not sent: the contest has started.')
                return False
            cause = await self._try_reminder(guild_id, key, contests)
            if cause is None:
                return True
            if cause is _NOT_SENT:
                return False
            what = self._reminder_text(guild_id, contests, before_secs)
            if self.task_map.get(guild_id, {}).get(key) is not asyncio.current_task():
                # Its settings or contests changed as it was sent: a reminder
                # that replaces it for the same time goes on trying.
                self.logger.info(f'{what} not sent: {cause}. It is no longer wanted.')
                return False
            if time.time() + wait >= start_time:
                self.logger.warning(
                    f'{what} not sent: {cause}. The contest starts before another try.'
                )
                return False
            self.logger.info(
                f'{what} not sent yet: {cause}. Trying again in {wait} seconds.'
            )
            await _sleep(wait)
            wait = min(2 * wait, _REMINDER_LONGEST_RETRY)

    async def _try_reminder(
        self, guild_id: int, key: _ReminderKey, contests: list[Any]
    ) -> str | None:
        """Send one contest reminder. None if it was sent; ``_NOT_SENT`` if it
        isn't to be: it can't be, which is warned of, or KCPC's contest
        reminders post Codeforces rounds in the server, which is logged at
        INFO; else the cause of a failure worth another try.
        """
        channel_id, role_id, start_time, before_secs, _ = key
        # The contests at its start as the last refresh found them: one kept
        # across refreshes shows a new name or duration.
        current = self.start_time_map.get(start_time)
        if current:
            contests = current
        what = self._reminder_text(guild_id, contests, before_secs)
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            return "the server can't be seen now"
        if await self._kcpc_reminds_of_codeforces(guild_id):
            self.logger.info(
                f"{what} not sent: KCPC's contest reminders post Codeforces rounds "
                'in this server.'
            )
            return _NOT_SENT
        channel = guild.get_channel(channel_id)
        role = guild.get_role(role_id)
        problems, level = _reminder_problems(guild, channel, role)
        if level != _SENDABLE:
            self.logger.warning(f'{what} not sent: {"; ".join(problems)}.')
            return _NOT_SENT
        # At most a role that can't be pinged: sent all the same.
        self._report_reminder_problems(guild, problems)
        assert isinstance(channel, discord.abc.Messageable)
        assert role is not None
        # The bot pings no role unless a message allows it: this one pings the
        # reminder role, and nobody else.
        mentions = discord.AllowedMentions(roles=[role], everyone=False, users=False)
        task = asyncio.current_task()
        assert task is not None
        self._sending_reminders.add(task)
        try:
            await channel.send(
                role.mention,
                embed=_reminder_embed(contests, _time_left(start_time, before_secs)),
                allowed_mentions=mentions,
                nonce=_reminder_nonce(key),
            )
        except discord.HTTPException as exc:
            if exc.status >= 500 or exc.status == 429:
                return f'Discord answered {exc.status} {_short(exc.text)}'.rstrip()
            refusal = f'{exc.status} {_short(exc.text)}'
            self.logger.warning(f'{what} not sent: Discord refused it ({refusal}).')
            return _NOT_SENT
        except _NETWORK_ERRORS as exc:
            return f'Discord gave no answer ({type(exc).__name__})'
        # Anything else, such as an error after the message was made, is
        # warned of by _send_reminder, and not tried again.
        finally:
            self._sending_reminders.discard(task)
        self.logger.info(f'{what} sent.')
        return None

    @hybrid.group(
        brief='Show the Codeforces contest reminder commands', fallback='show'
    )
    async def remind(self, ctx: GuildContext) -> None:
        """Show the commands for contest reminders, which ping a role before each
        Codeforces contest. Take the role with /remind on to be pinged. Where
        KCPC's contest reminders post Codeforces rounds, these aren't sent.
        """
        await ctx.send_help(ctx.command)

    @remind.command(
        brief='Post Codeforces contest reminders in this channel, pinging a role',
        usage='<role> <minutes...>',
        with_app_command=False,
    )
    async def here(self, ctx: GuildContext, role: discord.Role, *before: int) -> None:
        """Post Codeforces contest reminders in this channel, pinging the role
        you give. Each number after the role is a reminder, that many minutes
        before the contest: up to 10 of them, each once, from 1 to 43200 (30
        days). Members take the role themselves with /remind on, so choose a
        role just for pings. Where KCPC's contest reminders post Codeforces
        rounds, these aren't sent.

        Examples:
            ;remind here @Contests 60 10
        """
        if isinstance(ctx.channel, discord.Thread):
            raise ContestCogError(discord_common.NOT_IN_A_THREAD_MESSAGE)
        problem = await self._self_assignable_problem(role)
        if problem is not None:
            raise ContestCogError(UNSUITABLE_REMINDER_ROLE_TEXT.format(problem=problem))
        if not role.mentionable:
            raise ContestCogError(
                "Reminders can't ping that role. Allow anyone to mention it "
                '(Server Settings → Roles), then try again.'
            )
        if not 0 < len(before) <= MAX_REMINDER_TIMES or not all(map(_postable, before)):
            raise ContestCogError(REMINDER_TIMES_TEXT)
        repeated = sorted({mins for mins in before if before.count(mins) > 1})
        if repeated:
            raise ContestCogError(
                REPEATED_REMINDER_TIMES_TEXT.format(
                    times=', '.join(map(str, repeated)),
                    verb='is' if len(repeated) == 1 else 'are',
                )
            )
        before_sorted = sorted(before, reverse=True)
        await self.bot.user_db.reminders.set_reminder_settings(
            ctx.guild.id, ctx.channel.id, role.id, json.dumps(before_sorted)
        )
        saved = 'Reminder settings saved. `/remind settings` shows them.'
        if await self._kcpc_reminds_of_codeforces(ctx.guild.id):
            saved = f'{saved}\n\n{KCPC_REMINDS_TEXT}'
        await ctx.send(embed=discord_common.embed_success(saved))
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Stop posting contest reminders in this server')
    async def clear(self, ctx: GuildContext) -> None:
        """Stop posting contest reminders in this server, and forget their
        channel, role and times.

        Examples:
            ;remind clear
        """
        await self.bot.user_db.reminders.clear_reminder_settings(ctx.guild.id)
        await ctx.send(embed=discord_common.embed_success('Reminder settings cleared'))
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Show where and when contest reminders are posted')
    async def settings(self, ctx: GuildContext) -> None:
        """Show the channel that contest reminders are posted in, the role they
        ping and how many minutes before each contest they come.

        Examples:
            /remind settings
            ;remind settings
        """
        settings = await self.bot.user_db.reminders.get_reminder_settings(ctx.guild.id)
        if settings is None:
            await ctx.send(embed=discord_common.embed_neutral(NO_REMINDERS_TEXT))
            return
        before = _before_minutes(settings)
        channel, role = _channel_and_role(ctx.guild, settings)
        if channel is None:
            raise ContestCogError(REMINDER_CHANNEL_GONE_TEXT)
        if role is None:
            raise ContestCogError(REMINDER_ROLE_GONE_TEXT)
        embed = discord_common.embed_success('Current reminder settings')
        embed.add_field(name='Channel', value=channel.mention)
        embed.add_field(name='Role', value=role.mention)
        embed.add_field(name='Before', value=_times_field(before))
        if await self._kcpc_reminds_of_codeforces(ctx.guild.id):
            embed.description = f'{embed.description}\n\n{KCPC_REMINDS_TEXT}'
        await ctx.send(embed=embed)

    async def _get_remind_role(self, guild: discord.Guild) -> discord.Role:
        """The role that contest reminders ping, which members give themselves
        and take away again.

        ``ContestCogError`` if reminders aren't set up, or if the role is gone.
        Whether the bot may change who has it is checked by each command, every
        time: the role may have changed since an admin chose it, for example by
        gaining permissions.
        """
        settings = await self.bot.user_db.reminders.get_reminder_settings(guild.id)
        if settings is None:
            raise ContestCogError(NO_REMINDERS_TEXT)
        _, role = _channel_and_role(guild, settings)
        if role is None:
            raise ContestCogError(REMINDER_ROLE_GONE_TEXT)
        return role

    async def _self_assignable_problem(self, role: discord.Role) -> str | None:
        """Why members must not give themselves ``role``, or None: the bot
        must not hand it out, or it is a Codeforces rank's role.
        """
        problem = discord_common.self_assignable_problem(role, role.guild.me)
        if problem is None:
            problem = await bot_roles.purpose_problem(role, self.bot.user_db)
        return problem

    @remind.command(brief='Get pinged before Codeforces contests')
    async def on(self, ctx: GuildContext) -> None:
        """Give yourself the role that contest reminders ping, so that they ping
        you before each Codeforces contest. Where KCPC's contest reminders post
        Codeforces rounds, these aren't sent: if KCPC's posts ping a role,
        /notify contests on gives it to you.

        Examples:
            /remind on
            ;remind on
        """
        role = await self._get_remind_role(ctx.guild)
        problem = await self._self_assignable_problem(role)
        if problem is not None:
            raise ContestCogError(
                UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=problem)
            )
        author = ctx.author
        if not isinstance(author, discord.Member):
            raise ContestCogError(NOT_A_MEMBER_TEXT)
        if role in author.roles:
            embed = discord_common.embed_neutral(
                'You are already subscribed to contest reminders'
            )
        else:
            try:
                await discord_common.give_role(
                    author,
                    role,
                    reason='User subscribed to contest reminders',
                    self_service=True,
                )
            except discord_common.RoleRefused as e:
                raise ContestCogError(
                    UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=e.problem.text)
                ) from e
            embed = discord_common.embed_success(
                'Successfully subscribed to contest reminders'
            )
        if await self._kcpc_reminds_of_codeforces(ctx.guild.id):
            embed.description = f'{embed.description}\n\n{KCPC_REMINDS_ON_TEXT}'
        await ctx.send(embed=embed)

    @remind.command(brief='Stop getting pinged before Codeforces contests')
    async def off(self, ctx: GuildContext) -> None:
        """Take away your contest reminder role, so that reminders stop pinging
        you.

        Examples:
            /remind off
            ;remind off
        """
        role = await self._get_remind_role(ctx.guild)
        author = ctx.author
        if not isinstance(author, discord.Member):
            raise ContestCogError(NOT_A_MEMBER_TEXT)
        if role not in author.roles:
            embed = discord_common.embed_neutral(
                'You are not subscribed to contest reminders'
            )
        else:
            # Only what would raise the member's rights stops this, such as
            # one of TLE's roles: losing a ping role's permissions doesn't.
            problem = discord_common.self_removable_problem(role, ctx.guild.me)
            if problem is not None:
                raise ContestCogError(
                    UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=problem)
                )
            await author.remove_roles(
                role, reason='User unsubscribed from contest reminders'
            )
            embed = discord_common.embed_success(
                'Successfully unsubscribed from contest reminders'
            )
        await ctx.send(embed=embed)

    @discord_common.send_error_if(ContestCogError)
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Reminders(bot))
