import asyncio
import contextlib
import datetime as dt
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
    db,
    discord_common,
    events,
    hybrid,
    markdown,
    paginator,
    ranklist as rl,
    standings,
)
from tle.util.cache import CacheError, RanklistNotMonitored
from tle.util.context import NOT_A_MEMBER_TEXT, GuildContext
from tle.util.standings import ContestCogError

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

_CONTESTS_PER_PAGE = 5
_CONTEST_PAGINATE_WAIT_TIME = 5 * 60
_STANDINGS_PAGINATE_WAIT_TIME = 2 * 60
_FINISHED_CONTESTS_LIMIT = 5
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
# What a ranklist's ranks count. Codeforces' public standings can leave
# contestants out, and rank those listed among themselves, until the rating
# changes give everyone's official rank.
RANKLIST_LISTED_NOTE = (
    "Codeforces' public standings can leave contestants out: ranks count only "
    "those listed, and members left out aren't shown."
)
RANKLIST_PREDICTED_NOTE = (
    "Codeforces' public standings can leave contestants out until the rating "
    'changes are out: ranks and predicted changes count only those listed, and '
    "members left out aren't shown yet."
)
RANKLIST_OFFICIAL_NOTE = "Ranks and rating changes are Codeforces' official ones."


# The furthest before a contest that a reminder goes: 30 days, in minutes.
# Much more would not fit the float that schedules it.
MAX_REMINDER_MINUTES = 30 * 24 * 60


def _contest_start_time_format(contest: Any, tz: dt.timezone) -> str:
    start = dt.datetime.fromtimestamp(contest.startTimeSeconds, tz)
    return f'{start.strftime("%d %b %y, %H:%M")} {tz}'


def _contest_duration_format(contest: Any) -> str:
    duration_days, duration_hrs, duration_mins, _ = cf_common.time_format(
        contest.durationSeconds
    )
    duration = f'{duration_hrs}h {duration_mins}m'
    if duration_days > 0:
        duration = f'{duration_days}d ' + duration
    return duration


def _get_formatted_contest_desc(
    id_str: str, start: str, duration: str, url: str, max_duration_len: int
) -> str:
    em = '\N{EN SPACE}'
    sq = '\N{WHITE SQUARE WITH UPPER RIGHT QUADRANT}'
    desc = f'`{em}{id_str}{em}|{em}{start}{em}|{em}{duration.rjust(max_duration_len, em)}{em}|{em}`[`link {sq}`]({url} "Link to contest page")'  # noqa: E501
    return desc


def _get_embed_fields_from_contests(contests: Sequence[Any]) -> list[tuple[str, str]]:
    infos = [
        (
            contest.name,
            str(contest.id),
            _contest_start_time_format(contest, dt.timezone.utc),
            _contest_duration_format(contest),
            contest.register_url,
        )
        for contest in contests
    ]

    max_duration_len = max(len(duration) for _, _, _, duration, _ in infos)

    fields = []
    for name, id_str, start, duration, url in infos:
        value = _get_formatted_contest_desc(
            id_str, start, duration, url, max_duration_len
        )
        fields.append((markdown.escape(name), value))
    return fields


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
    for name, value in _get_embed_fields_from_contests(contests):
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


def _missing_reminder_permissions(guild: discord.Guild, channel: Any) -> list[str]:
    """The permissions the bot lacks to post reminders in ``channel``, as
    Discord names them.
    """
    permissions = channel.permissions_for(guild.me)
    return [
        name.replace('_', ' ').title()
        for name in _REMINDER_PERMISSIONS
        if not getattr(permissions, name)
    ]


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
    missing = _missing_reminder_permissions(guild, channel)
    if missing:
        problems.append(
            f'the bot lacks {", ".join(missing)} in {_channel_text(channel)}, so '
            'they fail until it has them'
        )
    level = _UNSENDABLE if missing else _SENDABLE
    # Discord notifies a role's members only if it is mentionable, or if the
    # bot may mention every role there.
    if not (role.mentionable or channel.permissions_for(guild.me).mention_everyone):
        problems.append(_unpingable_text(role, channel))
    return problems, level


class Contests(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot

        self.future_contests: list[Any] | None = None
        self.active_contests: list[Any] | None = None
        self.finished_contests: list[Any] | None = None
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

        self.member_converter: commands.MemberConverter = commands.MemberConverter()
        self.role_converter: commands.RoleConverter = commands.RoleConverter()

        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)
        # Where the contest list's refreshes come from, once loaded; none
        # without TLE's caches, as in tests.
        self._event_sys: events.EventSystem | None = None

    async def cog_load(self) -> None:
        # The caches start before the cogs load, and may have refreshed
        # already: the contests known now, then each refresh from now on.
        self._load_contest_lists()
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
        name='ContestListRefreshListener',
        event_cls=events.ContestListRefresh,
        with_lock=True,
    )
    async def _on_contest_list_refresh(self, _: events.ContestListRefresh) -> None:
        if self._load_contest_lists():
            await self._reschedule_all_tasks()

    def _load_contest_lists(self) -> bool:
        """Read the future, active and finished contests from the contest
        cache, and the start times reminders are for; whether there were any.
        A cache that never loaded leaves the lists unknown.
        """
        cf_cache = getattr(self.bot, 'cf_cache', None)
        if cf_cache is None or not cf_cache.contest_cache.contests:
            return False
        contest_cache = cf_cache.contest_cache
        # The cache's lists are shared, so the cog sorts copies. Future
        # contests are in order of start already.
        self.future_contests = list(contest_cache.get_contests_in_phase('BEFORE'))
        self.active_contests = sorted(
            (
                *contest_cache.get_contests_in_phase('CODING'),
                *contest_cache.get_contests_in_phase('PENDING_SYSTEM_TEST'),
                *contest_cache.get_contests_in_phase('SYSTEM_TEST'),
            ),
            key=lambda contest: contest.startTimeSeconds,
        )
        # The most recent _FINISHED_CONTESTS_LIMIT.
        self.finished_contests = sorted(
            contest_cache.get_contests_in_phase('FINISHED'),
            key=lambda contest: contest.end_time,
            reverse=True,
        )[:_FINISHED_CONTESTS_LIMIT]

        self.logger.info('Refreshed cache')
        self.start_time_map.clear()
        for contest in self.future_contests:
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
                settings = await self.bot.user_db.get_reminder_settings(guild_id)
        wanted: dict[_ReminderKey, list[Any]] = {}
        if settings is not None and self.start_time_map:
            channel_id, role_id = int(settings[0]), int(settings[1])
            before = json.loads(settings[2])
            guild = self.bot.get_guild(int(guild_id))
            if guild is None or guild.unavailable:
                # Such as a server unavailable as the bot reconnects: the
                # reminders it has still work, until one that can see it.
                self.logger.info(
                    f"Reminders of guild {guild_id} kept: the server can't be seen now."
                )
                return
            channel = guild.get_channel(channel_id)
            role = guild.get_role(role_id)
            problems, level = _reminder_problems(guild, channel, role)
            self._report_reminder_problems(guild, problems)
            if level != _STOPPED:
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
        can't be, which is warned of; else the cause of a failure worth
        another try.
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

    @staticmethod
    def _make_contest_pages(
        contests: list[Any], title: str
    ) -> list[tuple[str, discord.Embed]]:
        pages = []
        chunks = paginator.chunkify(contests, _CONTESTS_PER_PAGE)
        for chunk in chunks:
            embed = discord_common.cf_color_embed()
            for name, value in _get_embed_fields_from_contests(chunk):
                embed.add_field(name=name, value=value, inline=False)
            pages.append((title, embed))
        return pages

    async def _send_contest_list(
        self,
        ctx: GuildContext,
        contests: list[Any] | None,
        *,
        title: str,
        empty_msg: str,
    ) -> None:
        if contests is None:
            raise ContestCogError(
                "The contest list isn't loaded yet. Try again in a minute."
            )
        if len(contests) == 0:
            await ctx.send(embed=discord_common.embed_neutral(empty_msg))
            return
        pages = self._make_contest_pages(contests, title)
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=_CONTEST_PAGINATE_WAIT_TIME,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @hybrid.group(brief='Show the Codeforces contest list commands', fallback='show')
    async def clist(self, ctx: GuildContext) -> None:
        """Show the commands that list Codeforces contests: those to come, those
        running now and those that finished recently.
        """
        await ctx.send_help(ctx.command)

    @clist.command(brief='List upcoming Codeforces contests')
    async def future(self, ctx: GuildContext) -> None:
        """List the Codeforces contests that haven't started yet, soonest first.

        Examples:
            /clist future
            ;clist future
        """
        await self._send_contest_list(
            ctx,
            self.future_contests,
            title='Future contests on Codeforces',
            empty_msg='No future contests scheduled',
        )

    @clist.command(brief='List the Codeforces contests running now')
    async def active(self, ctx: GuildContext) -> None:
        """List the Codeforces contests running now, including those still in
        system testing.

        Examples:
            /clist active
            ;clist active
        """
        await self._send_contest_list(
            ctx,
            self.active_contests,
            title='Active contests on Codeforces',
            empty_msg='No contests currently active',
        )

    @clist.command(brief='List recently finished Codeforces contests')
    async def finished(self, ctx: GuildContext) -> None:
        """List the 5 Codeforces contests that finished most recently, latest
        first.

        Examples:
            /clist finished
            ;clist finished
        """
        await self._send_contest_list(
            ctx,
            self.finished_contests,
            title='Recently finished contests on Codeforces',
            empty_msg='No finished contests found',
        )

    @hybrid.group(
        brief='Show the Codeforces contest reminder commands', fallback='show'
    )
    async def remind(self, ctx: GuildContext) -> None:
        """Show the commands for contest reminders, which ping a role before each
        Codeforces contest. Take the role with /remind on to be pinged.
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
        before the contest. Members take the role themselves with /remind on,
        so choose a role just for pings.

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
        if not before or any(
            not 0 < before_mins <= MAX_REMINDER_MINUTES for before_mins in before
        ):
            raise ContestCogError(
                'Give one or more times to post reminders, each a number of '
                f'minutes from 1 to {MAX_REMINDER_MINUTES} (30 days).'
            )
        before_sorted = sorted(before, reverse=True)
        await self.bot.user_db.set_reminder_settings(
            ctx.guild.id, ctx.channel.id, role.id, json.dumps(before_sorted)
        )
        await ctx.send(
            embed=discord_common.embed_success(
                'Reminder settings saved. `/remind settings` shows them.'
            )
        )
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Stop posting contest reminders in this server')
    async def clear(self, ctx: GuildContext) -> None:
        """Stop posting contest reminders in this server, and forget their
        channel, role and times.

        Examples:
            ;remind clear
        """
        await self.bot.user_db.clear_reminder_settings(ctx.guild.id)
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
        settings = await self.bot.user_db.get_reminder_settings(ctx.guild.id)
        if settings is None:
            await ctx.send(embed=discord_common.embed_neutral(NO_REMINDERS_TEXT))
            return
        channel_id, role_id, before = settings
        channel_id, role_id, before = int(channel_id), int(role_id), json.loads(before)
        channel, role = ctx.guild.get_channel(channel_id), ctx.guild.get_role(role_id)
        if channel is None:
            raise ContestCogError(REMINDER_CHANNEL_GONE_TEXT)
        if role is None:
            raise ContestCogError(REMINDER_ROLE_GONE_TEXT)
        before_str = ', '.join(str(before_mins) for before_mins in before)
        embed = discord_common.embed_success('Current reminder settings')
        embed.add_field(name='Channel', value=channel.mention)
        embed.add_field(name='Role', value=role.mention)
        embed.add_field(
            name='Before', value=f'{before_str} minutes before each contest'
        )
        await ctx.send(embed=embed)

    async def _get_remind_role(self, guild: discord.Guild) -> discord.Role:
        """The role that contest reminders ping, which members give themselves
        and take away again.

        ``ContestCogError`` if reminders aren't set up, or if the role is gone.
        Whether the bot may change who has it is checked by each command, every
        time: the role may have changed since an admin chose it, for example by
        gaining permissions.
        """
        settings = await self.bot.user_db.get_reminder_settings(guild.id)
        if settings is None:
            raise ContestCogError(NO_REMINDERS_TEXT)
        _, role_id, _ = settings
        role = guild.get_role(int(role_id))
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
        you before each Codeforces contest.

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

    @staticmethod
    def _make_contest_embed_for_ranklist(ranklist: Any) -> discord.Embed:
        contest = ranklist.contest
        assert contest.phase != 'BEFORE', f'Contest {contest.id} has not started.'
        embed = discord_common.cf_color_embed(
            title=markdown.escape(contest.name), url=contest.url
        )
        phase = contest.phase.capitalize().replace('_', ' ')
        embed.add_field(name='Phase', value=phase)
        if ranklist.is_rated:
            embed.add_field(name='Deltas', value=ranklist.deltas_status)
        now = time.time()
        en = '\N{EN SPACE}'
        if contest.end_time > now:
            elapsed = cf_common.pretty_time_format(
                now - contest.startTimeSeconds, shorten=True
            )
            remaining = cf_common.pretty_time_format(
                contest.end_time - now, shorten=True
            )
            msg = f'{elapsed} elapsed{en}|{en}{remaining} remaining'
            embed.add_field(name='Tick tock', value=msg, inline=False)
        else:
            start = _contest_start_time_format(contest, dt.timezone.utc)
            duration = _contest_duration_format(contest)
            since = cf_common.pretty_time_format(
                now - contest.end_time, only_most_significant=True
            )
            msg = f'{start}{en}|{en}{duration}{en}|{en}Ended {since} ago'
            embed.add_field(name='When', value=msg, inline=False)
        if ranklist.official:
            embed.set_footer(text=RANKLIST_OFFICIAL_NOTE)
        elif ranklist.is_rated and ranklist.deltas_status != 'Final':
            embed.set_footer(text=RANKLIST_PREDICTED_NOTE)
        else:
            # Unrated, or with final rating changes but the listed ranks, as
            # in a team contest.
            embed.set_footer(text=RANKLIST_LISTED_NOTE)
        return embed

    # The ranklist's cooldown counts a use only once the command's arguments
    # are parsed, and a refusal that comes before any request to Codeforces
    # gives the use back: a mistake costs no wait. It is the whole server's,
    # so it would hold everyone back.
    @commands.command(
        brief="Show a Codeforces contest's standings for this server or given handles",
        usage='<contest_id> [handles...] [+server] [+official]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 30, commands.BucketType.guild)
    async def ranklist(self, ctx: GuildContext, contest_id: int, *args: str) -> None:
        """Show the standings of a Codeforces contest for this server's members,
        or for the handles you give. Name a member as !name, and add +server to
        include this server's members too. Add +official to leave out the
        contestants that an Educational round doesn't rate.

        Examples:
            ;ranklist 1950
            ;ranklist 1950 tourist !alice
            ;ranklist 1950 +official
        """
        (show_official,), handles = cf_common.filter_flags(args, ['+official'])
        handles = await cf_common.resolve_handles(
            ctx, self.member_converter, handles, maxcnt=None, default_to_all_server=True
        )
        contest = standings.get_contest(self.bot, ctx, contest_id)
        wait_msg = await ctx.send('Generating ranklist, please wait...')
        try:
            ranklist = await self._get_ranklist(ctx, contest, show_official)
        finally:
            # Gone whether the ranklist came or not.
            with contextlib.suppress(discord.HTTPException):
                await wait_msg.delete()
        await ctx.send(embed=self._make_contest_embed_for_ranklist(ranklist))
        await self._show_ranklist(
            channel=ctx.channel,
            contest_id=contest_id,
            handles=handles,
            ranklist=ranklist,
            ctx=ctx,
        )

    async def _get_ranklist(
        self, ctx: GuildContext, contest: Any, show_official: bool
    ) -> Any:
        """The ranklist of ``contest``: the one the cache keeps up to date, or
        else a new one from Codeforces.
        """
        try:
            return self.bot.cf_cache.ranklist_cache.get_ranklist(contest, show_official)
        except RanklistNotMonitored:
            if contest.phase == 'BEFORE':
                # Codeforces wasn't asked anything.
                discord_common.undo_cooldown(ctx)
                name = markdown.code(contest.name)
                raise ContestCogError(f"{name} hasn't started yet.")
            return await self.bot.cf_cache.ranklist_cache.generate_ranklist(
                contest.id, fetch_changes=True, rated_only=show_official
            )

    async def _show_ranklist(
        self,
        channel: discord.abc.Messageable,
        contest_id: int,
        handles: list[str],
        ranklist: Any,
        ctx: GuildContext | None = None,
    ) -> None:
        contest = self.bot.cf_cache.contest_cache.get_contest(contest_id)
        if ranklist is None:
            raise ContestCogError('No ranklist to show')
        rows = standings.standing_rows(ranklist, handles, virtual_only=False)
        if not rows:
            raise ContestCogError(
                'None of these handles are in the standings of '
                f'{markdown.code(contest.name)}.'
            )
        await paginator.paginate(
            channel,
            standings.standings_pages(contest, ranklist, rows),
            wait_time=_STANDINGS_PAGINATE_WAIT_TIME,
            ctx=ctx,
        )

    @discord_common.send_error_if(
        ContestCogError,
        rl.RanklistError,
        CacheError,
        cf_common.ResolveHandleError,
    )
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Contests(bot))
