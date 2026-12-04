import asyncio
import contextlib
import dataclasses
import datetime as dt
import functools
import json
import logging
import time
from collections import defaultdict, namedtuple
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands
from matplotlib import pyplot as plt

from tle.access.cog import RATED_VC_STAFF_WARNING, RATED_VC_WARNING
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    db,
    discord_common,
    events,
    graph_common as gc,
    markdown,
    paginator,
    ranklist as rl,
    table,
    tasks,
)
from tle.util.cache import CacheError, ContestNotFound, RanklistNotMonitored
from tle.util.ranklist import virtual

_CONTESTS_PER_PAGE = 5
_CONTEST_PAGINATE_WAIT_TIME = 5 * 60
_STANDINGS_PER_PAGE = 15
_STANDINGS_PAGINATE_WAIT_TIME = 2 * 60
_FINISHED_CONTESTS_LIMIT = 5
_WATCHING_RATED_VC_WAIT_TIME = 5 * 60  # seconds
_RATED_VC_EXTRA_TIME = 10 * 60  # seconds
# How long after its end a rated virtual contest waits for its channel, if the
# channel is gone, and after which one still unfinished is warned of.
_RATED_VC_GRACE_TIME = 60 * 60  # seconds
_MIN_RATED_CONTESTANTS_FOR_RATED_VC = 50
# How long a rated virtual contest's sign-up stays open, and how many members
# may join it: each costs a Codeforces request every 5 minutes while it runs.
_RATED_VC_SIGNUP_TIME = 5 * 60  # seconds
_RATED_VC_MAX_MEMBERS = 25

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
# roles that it must not hand out (see discord_common.self_assignable_problem),
# and takes it away only if that can't raise their rights
# (self_removable_problem).
UNSUITABLE_REMINDER_ROLE_TEXT = (
    "That role can't be the reminder role: {problem}. Members give it to "
    'themselves with `/remind on`, so choose a role just for pings.'
)
UNASSIGNABLE_REMINDER_ROLE_TEXT = (
    "I can't change who has the reminder role: {problem}. Ask an admin to "
    'choose a role just for pings.'
)
RATED_VC_CHANNEL_SET_TEXT = 'This is now the rated virtual contest channel.'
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
# Under a page of standings that shows a member whom the public standings
# leave out, as a comment in the page's yaml.
UNLISTED_NOTE = (
    "# * Not in Codeforces' public standings: official rank and rating change only"
)
VC_RANKLIST_NOTE = (
    "Scored from members' virtual submissions, and ranked among the contestants "
    'Codeforces lists publicly.'
)
RATED_VC_START_TEXT = (
    'Start it on Codeforces as a virtual contest, on your own, within {minutes} '
    'minutes.'
)
UNSCORABLE_RATED_VC_TEXT = (
    "{name} can't be a rated virtual contest: the bot scores only contests in "
    'Codeforces or ICPC format.'
)
# The sign-up of a rated virtual contest, and why a Join or a Leave is refused.
RATED_VC_NAMES_TEXT = (
    'Name nobody: members take part by pressing Join under the sign-up that '
    '`;ratedvc <contest_id>` posts.'
)
RATED_VC_SIGNUP_OPEN_TEXT = (
    'This server has a sign-up open already: {link}. Start another once it closes.'
)
RATED_VC_FULL_TEXT = (
    'This rated virtual contest is full: it takes at most {limit} members.'
)
RATED_VC_CLOSED_TEXT = 'This sign-up has closed.'
RATED_VC_JOINED_TEXT = 'You have joined already.'
RATED_VC_CHECKING_TEXT = 'Your Join is still being checked. Try again in a moment.'
RATED_VC_OTHER_SIGNUP_TEXT = (
    'You have joined a sign-up in another server. Leave it first.'
)
RATED_VC_NO_HANDLE_TEXT = 'Link your Codeforces handle first, with `/link codeforces`.'
RATED_VC_BUSY_TEXT = 'You are in a rated virtual contest already.'
RATED_VC_VISITED_TEXT = "You have submitted to {name} already, so you can't take part."
RATED_VC_CODEFORCES_TEXT = "Codeforces didn't answer. Try again in a moment."
RATED_VC_NOT_JOINED_TEXT = "You haven't joined this sign-up."
RATED_VC_ENDED_TEXT = 'This rated virtual contest has ended.'
RATED_VC_NOT_IN_TEXT = "You aren't in this rated virtual contest."
RATED_VC_NOTHING_TO_LEAVE_TEXT = (
    'You are in no sign-up or rated virtual contest of this server.'
)
RATED_VC_NOBODY_TEXT = "Nobody joined {name}, so it doesn't start."
RATED_VC_ALL_BUSY_TEXT = (
    'Everyone who joined {name} is in another rated virtual contest already, so '
    "it doesn't start."
)
RATED_VC_LEFT_SIGNUP_TEXT = 'You left the sign-up.'
RATED_VC_LEFT_TEXT = "You left the rated virtual contest: it won't change your rating."
# The marks after a handle in standings: a virtual contestant, and a member
# whom the public standings leave out.
_PARTY_MARKS = {'VIRTUAL': '#', rl.UNLISTED: '*'}


class ContestCogError(commands.CommandError):
    pass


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


async def _send_reminder_at(
    channel: discord.TextChannel,
    role: discord.Role,
    contests: list[Any],
    before_secs: int,
    send_time: float,
) -> None:
    delay = send_time - time.time()
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    values = cf_common.time_format(before_secs)

    def make(value: int, label: str) -> str:
        tmp = f'{value} {label}'
        return tmp if value == 1 else tmp + 's'

    labels = 'day hr min sec'.split()
    before_str = ' '.join(
        make(value, label)
        for label, value in zip(labels, values, strict=False)
        if value > 0
    )
    desc = f'About to start in {before_str}'
    embed = discord_common.cf_color_embed(description=desc)
    for name, value in _get_embed_fields_from_contests(contests):
        embed.add_field(name=name, value=value)
    # The bot pings no role unless a message allows it: this one pings the
    # reminder role, and nobody else.
    mentions = discord.AllowedMentions(roles=[role], everyone=False, users=False)
    await channel.send(role.mention, embed=embed, allowed_mentions=mentions)


@dataclasses.dataclass(eq=False)
class _SignUp:
    """The open sign-up of a rated virtual contest. It is kept in memory only:
    a restart drops it.
    """

    guild_id: int
    # Where it was posted, and where the contest starts.
    channel: Any
    contest: Any
    closes_at: float
    color: int
    # The members who joined, with their handles, in the order they joined.
    joined: dict[int, str] = dataclasses.field(default_factory=dict)
    # The members whose Join is being checked: each holds a place.
    checking: set[int] = dataclasses.field(default_factory=set)
    # The members refused for having submitted to the contest, so that
    # Codeforces isn't asked again.
    seen_contest: set[int] = dataclasses.field(default_factory=set)
    open: bool = True
    message: discord.Message | None = None
    view: 'RatedVcSignUpView | None' = None
    task: 'asyncio.Task[None] | None' = None
    # Held while the message is edited, so that an edit showing who has joined
    # can't land after the one that closes it.
    edit_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)

    def holds(self, member_id: int) -> bool:
        """Whether the member joined, or their Join is being checked."""
        return member_id in self.joined or member_id in self.checking


async def _answer(
    interaction: discord.Interaction, flow: Awaitable[str], *, deferred: bool
) -> bool:
    """Answer a button press privately: what ``flow`` did, or why it was
    refused. Whether it did anything.
    """
    try:
        text = await flow
    except ContestCogError as refused:
        embed = discord_common.embed_alert(refused)
        done = False
    else:
        embed = discord_common.embed_success(text)
        done = True
    if deferred:
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)
    return done


class RatedVcSignUpView(discord.ui.View):
    """The Join and Leave buttons of a rated virtual contest's sign-up.

    Join counts as ratedvc, and Leave as ratedvc leave, for the access rules:
    who may use them, and whether this server switched them off. Channels don't
    count, as the sign-up was posted where ratedvc is allowed. The buttons
    don't time out: the cog disables them when the contest starts.
    """

    def __init__(self, cog: 'Contests', signup: _SignUp) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.signup = signup

    @discord.ui.button(label='Join', style=discord.ButtonStyle.success)
    async def join_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'ratedvc'):
            return
        # Codeforces is asked, which can take longer than an answer may.
        await interaction.response.defer(ephemeral=True, thinking=True)
        if await _answer(
            interaction,
            self.cog.join_signup(self.signup, interaction.user.id),
            deferred=True,
        ):
            await self.cog.refresh_signup(self.signup)

    @discord.ui.button(label='Leave', style=discord.ButtonStyle.secondary)
    async def leave_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'ratedvc leave'):
            return
        if await _answer(
            interaction,
            self.cog.leave_signup(self.signup, interaction.user.id),
            deferred=False,
        ):
            await self.cog.refresh_signup(self.signup)


class RatedVcLeaveView(discord.ui.View):
    """The Leave button under the start of a rated virtual contest. It counts
    as ratedvc leave for the access rules, and times out when the contest
    ends; ;ratedvc leave works after a restart too.
    """

    def __init__(self, cog: 'Contests', vc_id: int, *, finish_time: float) -> None:
        super().__init__(timeout=self._left(finish_time))
        self.cog = cog
        self.vc_id = vc_id
        self.finish_time = finish_time
        self.message: discord.Message | None = None

    @staticmethod
    def _left(finish_time: float) -> float:
        return max(finish_time - time.time(), 1.0)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # discord.py restarts the timeout after each press, from what this
        # sets: the time left, so that it still ends with the contest.
        self.timeout = self._left(self.finish_time)
        return True

    @discord.ui.button(label='Leave', style=discord.ButtonStyle.secondary)
    async def leave_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'ratedvc leave'):
            return
        await _answer(
            interaction,
            self.cog.leave_rated_vc(self.vc_id, interaction.user.id),
            deferred=False,
        )

    async def on_timeout(self) -> None:
        self.cog.leave_views.discard(self)
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)


class Contests(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot: commands.Bot = bot

        self.future_contests: list[Any] | None = None
        self.active_contests: list[Any] | None = None
        self.finished_contests: list[Any] | None = None
        self.start_time_map: defaultdict[int, list[Any]] = defaultdict(list)
        self.task_map: defaultdict[int, list[asyncio.Task[None]]] = defaultdict(list)

        self.member_converter: commands.MemberConverter = commands.MemberConverter()
        self.role_converter: commands.RoleConverter = commands.RoleConverter()

        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)
        # The last error that kept each rated virtual contest from being
        # updated, as its repr, and those warned of for not finishing in time.
        self._rated_vc_errors: dict[int, str] = {}
        self._overdue_rated_vcs: set[int] = set()
        # The open sign-up of each server, at most one, and the Leave buttons
        # of the contests that started since the cog loaded.
        self._signups: dict[int, _SignUp] = {}
        self.leave_views: set[RatedVcLeaveView] = set()

    async def cog_unload(self) -> None:
        for signup in self._signups.values():
            signup.open = False
            if signup.task is not None:
                signup.task.cancel()
            if signup.view is not None:
                signup.view.stop()
        self._signups.clear()
        for view in self.leave_views:
            view.stop()
        self.leave_views.clear()

    @commands.Cog.listener()
    @discord_common.once
    async def on_ready(self) -> None:
        assert isinstance(self._update_task, tasks.Task)
        self._update_task.start()
        assert isinstance(self._watch_rated_vcs_task, tasks.Task)
        self._watch_rated_vcs_task.start()

    @tasks.task_spec(
        name='ContestCogUpdate',
        waiter=tasks.Waiter.for_event(events.ContestListRefresh),
    )
    async def _update_task(self, _: Any) -> None:
        contest_cache = self.bot.cf_cache.contest_cache
        self.future_contests = contest_cache.get_contests_in_phase('BEFORE')
        self.active_contests = (
            contest_cache.get_contests_in_phase('CODING')
            + contest_cache.get_contests_in_phase('PENDING_SYSTEM_TEST')
            + contest_cache.get_contests_in_phase('SYSTEM_TEST')
        )
        self.finished_contests = contest_cache.get_contests_in_phase('FINISHED')

        # Future contests already sorted by start time.
        self.active_contests.sort(key=lambda contest: contest.startTimeSeconds)
        self.finished_contests.sort(key=lambda contest: contest.end_time, reverse=True)
        # Keep most recent _FINISHED_LIMIT
        self.finished_contests = self.finished_contests[:_FINISHED_CONTESTS_LIMIT]

        self.logger.info('Refreshed cache')
        self.start_time_map.clear()
        for contest in self.future_contests:
            if not cf_common.is_nonstandard_contest(contest):
                # Exclude non-standard contests from reminders.
                self.start_time_map[contest.startTimeSeconds].append(contest)
        await self._reschedule_all_tasks()

    async def _reschedule_all_tasks(self) -> None:
        for guild in self.bot.guilds:
            await self._reschedule_tasks(guild.id)

    async def _reschedule_tasks(self, guild_id: int) -> None:
        for task in self.task_map[guild_id]:
            task.cancel()
        self.task_map[guild_id].clear()
        self.logger.info(f'Tasks for guild {guild_id} cleared')
        if not self.start_time_map:
            return
        try:
            settings = await self.bot.user_db.get_reminder_settings(guild_id)
        except db.DatabaseDisabledError:
            return
        if settings is None:
            return
        channel_id, role_id, before = settings
        channel_id, role_id, before = int(channel_id), int(role_id), json.loads(before)
        guild = self.bot.get_guild(guild_id)
        channel, role = guild.get_channel(channel_id), guild.get_role(role_id)
        for start_time, contests in self.start_time_map.items():
            for before_mins in before:
                before_secs = 60 * before_mins
                task = asyncio.create_task(
                    _send_reminder_at(
                        channel, role, contests, before_secs, start_time - before_secs
                    )
                )
                self.task_map[guild_id].append(task)
        self.logger.info(
            f'{len(self.task_map[guild_id])} tasks scheduled for guild {guild_id}'
        )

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
        ctx: commands.Context,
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

    @commands.hybrid_group(
        brief='Show the Codeforces contest list commands', fallback='show'
    )
    async def clist(self, ctx: commands.Context) -> None:
        """Show the commands that list Codeforces contests: those to come, those
        running now and those that finished recently.
        """
        await ctx.send_help(ctx.command)

    @clist.command(brief='List upcoming Codeforces contests')
    async def future(self, ctx: commands.Context) -> None:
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
    async def active(self, ctx: commands.Context) -> None:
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
    async def finished(self, ctx: commands.Context) -> None:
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

    @commands.hybrid_group(
        brief='Show the Codeforces contest reminder commands', fallback='show'
    )
    async def remind(self, ctx: commands.Context) -> None:
        """Show the commands for contest reminders, which ping a role before each
        Codeforces contest. Take the role with /remind on to be pinged.
        """
        await ctx.send_help(ctx.command)

    @remind.command(
        brief='Post Codeforces contest reminders in this channel, pinging a role',
        usage='<role> <minutes...>',
        with_app_command=False,
    )
    async def here(
        self, ctx: commands.Context, role: discord.Role, *before: int
    ) -> None:
        """Post Codeforces contest reminders in this channel, pinging the role
        you give. Each number after the role is a reminder, that many minutes
        before the contest. Members take the role themselves with /remind on,
        so choose a role just for pings.

        Examples:
            ;remind here @Contests 60 10
        """
        if isinstance(ctx.channel, discord.Thread):
            raise ContestCogError(discord_common.NOT_IN_A_THREAD_MESSAGE)
        problem = discord_common.self_assignable_problem(role, ctx.guild.me)
        if problem is not None:
            raise ContestCogError(UNSUITABLE_REMINDER_ROLE_TEXT.format(problem=problem))
        if not role.mentionable:
            raise ContestCogError(
                "Reminders can't ping that role. Allow anyone to mention it "
                '(Server Settings → Roles), then try again.'
            )
        if not before or any(before_mins <= 0 for before_mins in before):
            raise ContestCogError(
                'Give one or more times to post reminders, each a number of '
                'minutes above 0.'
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
    async def clear(self, ctx: commands.Context) -> None:
        """Stop posting contest reminders in this server, and forget their
        channel, role and times.

        Examples:
            ;remind clear
        """
        await self.bot.user_db.clear_reminder_settings(ctx.guild.id)
        await ctx.send(embed=discord_common.embed_success('Reminder settings cleared'))
        await self._reschedule_tasks(ctx.guild.id)

    @remind.command(brief='Show where and when contest reminders are posted')
    async def settings(self, ctx: commands.Context) -> None:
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

    @remind.command(brief='Get pinged before Codeforces contests')
    async def on(self, ctx: commands.Context) -> None:
        """Give yourself the role that contest reminders ping, so that they ping
        you before each Codeforces contest.

        Examples:
            /remind on
            ;remind on
        """
        role = await self._get_remind_role(ctx.guild)
        problem = discord_common.self_assignable_problem(role, ctx.guild.me)
        if problem is not None:
            raise ContestCogError(
                UNASSIGNABLE_REMINDER_ROLE_TEXT.format(problem=problem)
            )
        if role in ctx.author.roles:
            embed = discord_common.embed_neutral(
                'You are already subscribed to contest reminders'
            )
        else:
            await ctx.author.add_roles(
                role, reason='User subscribed to contest reminders'
            )
            embed = discord_common.embed_success(
                'Successfully subscribed to contest reminders'
            )
        await ctx.send(embed=embed)

    @remind.command(brief='Stop getting pinged before Codeforces contests')
    async def off(self, ctx: commands.Context) -> None:
        """Take away your contest reminder role, so that reminders stop pinging
        you.

        Examples:
            /remind off
            ;remind off
        """
        role = await self._get_remind_role(ctx.guild)
        if role not in ctx.author.roles:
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
            await ctx.author.remove_roles(
                role, reason='User unsubscribed from contest reminders'
            )
            embed = discord_common.embed_success(
                'Successfully unsubscribed from contest reminders'
            )
        await ctx.send(embed=embed)

    @staticmethod
    def _get_cf_or_ioi_standings_table(
        problem_indices: Sequence[str],
        handle_standings: Sequence[tuple[str, Any]],
        deltas: Sequence[int | None] | None = None,
        *,
        mode: str,
    ) -> tuple[str, str, list[str], list[list[Any]]]:
        assert mode in ('cf', 'ioi')

        def maybe_int(value: Any) -> Any:
            return int(value) if mode == 'cf' else value

        header_style = '{:>} {:<}    {:^}  ' + '  '.join(
            ['{:^}'] * len(problem_indices)
        )
        body_style = '{:>} {:<}    {:>}  ' + '  '.join(['{:>}'] * len(problem_indices))
        header = ['#', 'Handle', '='] + list(problem_indices)
        if deltas:
            header_style += '  {:^}'
            body_style += '  {:>}'
            header += ['\N{INCREMENT}']

        body = []
        for handle, standing in handle_standings:
            mark = _PARTY_MARKS.get(standing.party.participantType, '')
            tokens = [standing.rank, handle + ':' + mark]
            if standing.party.participantType != rl.UNLISTED:
                tokens.append(maybe_int(standing.points))
                for problem_result in standing.problemResults:
                    score = ''
                    if problem_result.points:
                        score = str(maybe_int(problem_result.points))
                    tokens.append(score)
            # An unlisted row has no results, and table.Table needs every cell.
            tokens += [''] * (3 + len(problem_indices) - len(tokens))
            body.append(tokens)

        if deltas:
            for tokens, delta in zip(body, deltas, strict=False):
                tokens.append('' if delta is None else f'{delta:+}')
        return header_style, body_style, header, body

    @staticmethod
    def _get_icpc_standings_table(
        problem_indices: Sequence[str],
        handle_standings: Sequence[tuple[str, Any]],
        deltas: Sequence[int | None] | None = None,
    ) -> tuple[str, str, list[str], list[list[Any]]]:
        header_style = '{:>} {:<}    {:^}  {:^}  ' + '  '.join(
            ['{:^}'] * len(problem_indices)
        )
        body_style = '{:>} {:<}    {:>}  {:>}  ' + '  '.join(
            ['{:<}'] * len(problem_indices)
        )
        header = ['#', 'Handle', '=', '-'] + list(problem_indices)
        if deltas:
            header_style += '  {:^}'
            body_style += '  {:>}'
            header += ['\N{INCREMENT}']

        body = []
        for handle, standing in handle_standings:
            mark = _PARTY_MARKS.get(standing.party.participantType, '')
            tokens = [standing.rank, handle + ':' + mark]
            if standing.party.participantType != rl.UNLISTED:
                tokens += [int(standing.points), int(standing.penalty)]
                for problem_result in standing.problemResults:
                    score = '+' if problem_result.points else ''
                    if problem_result.rejectedAttemptCount:
                        penalty = str(problem_result.rejectedAttemptCount)
                        if problem_result.points:
                            score += penalty
                        else:
                            score = '-' + penalty
                    tokens.append(score)
            # An unlisted row has no results, and table.Table needs every cell.
            tokens += [''] * (4 + len(problem_indices) - len(tokens))
            body.append(tokens)

        if deltas:
            for tokens, delta in zip(body, deltas, strict=False):
                tokens.append('' if delta is None else f'{delta:+}')
        return header_style, body_style, header, body

    def _make_standings_pages(
        self,
        contest: Any,
        problem_indices: list[str],
        handle_standings: list[tuple[str, Any]],
        deltas: list[int | None] | None = None,
    ) -> list[tuple[str, None]]:
        pages = []
        handle_standings_chunks = paginator.chunkify(
            handle_standings, _STANDINGS_PER_PAGE
        )
        num_chunks = len(handle_standings_chunks)
        delta_chunks: list[Sequence[Any] | None]
        if deltas:
            delta_chunks = list(paginator.chunkify(deltas, _STANDINGS_PER_PAGE))
        else:
            delta_chunks = [None] * num_chunks

        get_table: Callable[..., tuple[str, str, list[str], list[list[Any]]]]
        if contest.type == 'CF':
            get_table = functools.partial(
                self._get_cf_or_ioi_standings_table, mode='cf'
            )
        elif contest.type == 'ICPC':
            get_table = self._get_icpc_standings_table
        elif contest.type == 'IOI':
            get_table = functools.partial(
                self._get_cf_or_ioi_standings_table, mode='ioi'
            )
        else:
            raise AssertionError(f'Unexpected contest type {contest.type}')

        num_pages = 1
        for handle_standings_chunk, delta_chunk in zip(
            handle_standings_chunks, delta_chunks, strict=False
        ):
            header_style, body_style, header, body = get_table(
                problem_indices, handle_standings_chunk, delta_chunk
            )
            t = table.Table(table.Style(header=header_style, body=body_style))
            t += table.Header(*header)
            t += table.Line('\N{EM DASH}')
            for row in body:
                t += table.Data(*row)
            t += table.Line('\N{EM DASH}')
            page_num_footer = (
                f' # Page: {num_pages} / {num_chunks}' if num_chunks > 1 else ''
            )
            unlisted = any(
                standing.party.participantType == rl.UNLISTED
                for _, standing in handle_standings_chunk
            )
            note = f'{UNLISTED_NOTE}\n' if unlisted else ''

            # We use yaml to get nice colors in the ranklist.
            rows = markdown.code_block_text(str(t))
            content = f'```yaml\n{rows}\n{note}{page_num_footer}```'
            pages.append((content, None))
            num_pages += 1

        return pages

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

    @staticmethod
    def _make_contest_embed_for_vc_ranklist(
        ranklist: Any,
        vc_start_time: float | None = None,
        vc_end_time: float | None = None,
    ) -> discord.Embed:
        contest = ranklist.contest
        embed = discord_common.cf_color_embed(
            title=markdown.escape(contest.name), url=contest.url
        )
        embed.set_author(name='Virtual contest standings')
        now = time.time()
        if vc_start_time and vc_end_time:
            en = '\N{EN SPACE}'
            elapsed = cf_common.pretty_time_format(now - vc_start_time, shorten=True)
            remaining = cf_common.pretty_time_format(
                max(0, vc_end_time - now), shorten=True
            )
            msg = f'{elapsed} elapsed{en}|{en}{remaining} remaining'
            embed.add_field(name='Tick tock', value=msg, inline=False)
        embed.set_footer(text=VC_RANKLIST_NOTE)
        return embed

    # The cooldowns of ranklist, ratedvc and vcrating count a use only once the
    # command's arguments are parsed, and a refusal that comes before any
    # request to Codeforces gives the use back: a mistake costs no wait.
    # Ranklist's cooldown is the whole server's, so it would hold everyone
    # back.
    @commands.command(
        brief="Show a Codeforces contest's standings for this server or given handles",
        usage='<contest_id> [handles...] [+server] [+official]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 30, commands.BucketType.guild)
    async def ranklist(
        self, ctx: commands.Context, contest_id: int, *args: str
    ) -> None:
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
        contest = self._get_contest(ctx, contest_id)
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

    def _get_contest(self, ctx: commands.Context, contest_id: int) -> Any:
        """The contest ``contest_id`` in the bot's Codeforces contest list.

        If the list has no such contest, ``ContestNotFound``, and the use that
        the cooldown of ``ctx``'s command counted is given back.
        """
        try:
            return self.bot.cf_cache.contest_cache.get_contest(contest_id)
        except ContestNotFound:
            discord_common.undo_cooldown(ctx)
            raise

    async def _get_ranklist(
        self, ctx: commands.Context, contest: Any, show_official: bool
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
        channel: discord.TextChannel,
        contest_id: int,
        handles: list[str],
        ranklist: Any,
        vc: bool = False,
        delete_after: float | None = None,
        ctx: commands.Context | None = None,
    ) -> None:
        contest = self.bot.cf_cache.contest_cache.get_contest(contest_id)
        if ranklist is None:
            raise ContestCogError('No ranklist to show')

        handle_standings = []
        for handle in handles:
            try:
                standing = ranklist.get_standing_row(handle)
            except rl.HandleNotPresentError:
                continue

            # Database has correct handle ignoring case, update to it
            handle = rl.Ranklist.get_ranklist_lookup_key(standing)
            if vc and standing.party.participantType != 'VIRTUAL':
                continue
            handle_standings.append((handle, standing))

        if not handle_standings:
            error = (
                'None of these handles are in the standings of '
                f'{markdown.code(contest.name)}.'
            )
            if vc:
                await channel.send(
                    embed=discord_common.embed_alert(error), delete_after=delete_after
                )
                return
            raise ContestCogError(error)

        # By rank, and a better score first among equal ranks, such as an
        # unrated row's and the rated row below it in an Educational round.
        handle_standings.sort(
            key=lambda data: (data[1].rank, -data[1].points, data[1].penalty)
        )
        deltas = None
        if ranklist.is_rated:
            deltas = [
                ranklist.get_delta(handle) for handle, standing in handle_standings
            ]

        problem_indices = [problem.index for problem in ranklist.problems]
        pages = self._make_standings_pages(
            contest, problem_indices, handle_standings, deltas
        )
        await paginator.paginate(
            channel,
            pages,
            wait_time=_STANDINGS_PAGINATE_WAIT_TIME,
            delete_after=delete_after,
            ctx=ctx,
        )

    @commands.group(
        brief='Post a sign-up for a rated virtual contest',
        usage='<contest_id>',
        invoke_without_command=True,
        cooldown_after_parsing=True,
        help=f"""Post a sign-up for a rated virtual contest: a past Codeforces
        contest, replayed by the members who join. Members take part by pressing
        Join under it, at most {_RATED_VC_MAX_MEMBERS}, and leave with its Leave
        button or ;ratedvc leave. After {_RATED_VC_SIGNUP_TIME // 60} minutes it
        starts for those who joined, and lasts as long as the contest, plus
        {_RATED_VC_EXTRA_TIME // 60} minutes to start it on Codeforces. It must
        be a rated contest in Codeforces or ICPC format. Each member who joins
        needs a Codeforces handle linked here, and no submissions to it. Use it
        in the rated virtual contest channel, where the standings follow every
        5 minutes.

        Examples:
            ;ratedvc 1950
        """,
    )
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def ratedvc(
        self, ctx: commands.Context, contest_id: int, *, members: str = ''
    ) -> None:
        ratedvc_channel_id = await self.bot.user_db.get_rated_vc_channel(ctx.guild.id)
        if not ratedvc_channel_id:
            discord_common.undo_cooldown(ctx)
            raise ContestCogError(
                'There is no rated virtual contest channel yet. Ask an admin to '
                'set one.'
            )
        if ctx.channel.id != ratedvc_channel_id:
            discord_common.undo_cooldown(ctx)
            raise ContestCogError(
                f'Use this command in <#{ratedvc_channel_id}>, the rated virtual '
                'contest channel.'
            )
        if members:
            # Members join by pressing a button: nobody takes part unasked.
            discord_common.undo_cooldown(ctx)
            raise ContestCogError(RATED_VC_NAMES_TEXT)
        refusal = self._open_signup_refusal(ctx.guild.id)
        if refusal is not None:
            discord_common.undo_cooldown(ctx)
            raise ContestCogError(refusal)
        contest = self._get_contest(ctx, contest_id)
        if contest.type not in virtual.SCORABLE_TYPES:
            # The bot couldn't score it. Codeforces wasn't asked anything.
            discord_common.undo_cooldown(ctx)
            raise ContestCogError(
                UNSCORABLE_RATED_VC_TEXT.format(name=markdown.code(contest.name))
            )
        try:
            (await cf.contest.ratingChanges(contest_id=contest_id))[
                _MIN_RATED_CONTESTANTS_FOR_RATED_VC - 1
            ]
        except (cf.RatingChangesUnavailableError, IndexError):
            error = (
                f"{markdown.code(contest.name)} can't be a rated virtual contest: "
                'fewer than '
                f'{_MIN_RATED_CONTESTANTS_FOR_RATED_VC} contestants were rated in '
                "it, or its rating changes aren't out yet."
            )
            raise ContestCogError(error)
        # Another may have opened while Codeforces was asked.
        refusal = self._open_signup_refusal(ctx.guild.id)
        if refusal is not None:
            raise ContestCogError(refusal)
        signup = _SignUp(
            guild_id=ctx.guild.id,
            channel=ctx.channel,
            contest=contest,
            closes_at=time.time() + _RATED_VC_SIGNUP_TIME,
            color=discord_common.random_cf_color(),
        )
        signup.view = RatedVcSignUpView(self, signup)
        # Held before the post, so that no other opens meanwhile.
        self._signups[ctx.guild.id] = signup
        try:
            signup.message = await ctx.send(
                embed=self._signup_embed(signup), view=signup.view
            )
        except BaseException:
            del self._signups[ctx.guild.id]
            signup.view.stop()
            raise
        signup.task = asyncio.create_task(self._run_signup(signup))

    @ratedvc.command(name='leave', brief='Leave the rated virtual contest you joined')
    async def ratedvc_leave(self, ctx: commands.Context) -> None:
        """Leave this server's sign-up that you joined, or the rated virtual
        contest of this server that you are in, so that it doesn't change your
        rating. Once the contest has ended, you can't leave it.

        Examples:
            ;ratedvc leave
        """
        signup = self._signups.get(ctx.guild.id)
        if signup is not None and signup.holds(ctx.author.id):
            text = await self.leave_signup(signup, ctx.author.id)
            await ctx.send(embed=discord_common.embed_success(text))
            await self.refresh_signup(signup)
            return
        vc = await self.bot.user_db.get_ongoing_rated_vc_of(str(ctx.author.id))
        if vc is None or str(vc.guild_id) != str(ctx.guild.id):
            raise ContestCogError(RATED_VC_NOTHING_TO_LEAVE_TEXT)
        text = await self.leave_rated_vc(vc.id, ctx.author.id)
        await ctx.send(embed=discord_common.embed_success(text))

    def _open_signup_refusal(self, guild_id: int) -> str | None:
        """Why the server ``guild_id`` can't open a sign-up, or None if it can."""
        signup = self._signups.get(guild_id)
        if signup is None:
            return None
        link = (
            signup.channel.mention
            if signup.message is None
            else signup.message.jump_url
        )
        return RATED_VC_SIGNUP_OPEN_TEXT.format(link=link)

    def _signup_embed(self, signup: _SignUp) -> discord.Embed:
        contest = signup.contest
        minutes = (contest.durationSeconds + _RATED_VC_EXTRA_TIME) // 60
        if signup.open:
            status = (
                'Press **Join** to take part. It starts '
                f'<t:{int(signup.closes_at)}:R> for everyone who joined.'
            )
        else:
            status = 'The sign-up has closed.'
        rules = (
            f'You will have {minutes} minutes to finish it. Start it on '
            'Codeforces as a virtual contest, on your own, within '
            f'{_RATED_VC_EXTRA_TIME // 60} minutes of the start. You need a '
            'Codeforces handle linked in this server, and no submissions to it.'
        )
        embed = discord.Embed(
            title=f'Rated virtual contest: {markdown.escape(contest.name)}',
            description=f'{status}\n\n{rules}',
            url=contest.url,
            color=signup.color,
        )
        joined = ' '.join(f'<@{member_id}>' for member_id in signup.joined)
        embed.add_field(
            name=f'Joined ({len(signup.joined)}/{_RATED_VC_MAX_MEMBERS})',
            value=joined or 'Nobody yet.',
            inline=False,
        )
        return embed

    async def refresh_signup(self, signup: _SignUp) -> None:
        """Show who has joined ``signup`` now, unless it has closed."""
        async with signup.edit_lock:
            if signup.message is None or not signup.open:
                return
            with contextlib.suppress(discord.HTTPException):
                await signup.message.edit(embed=self._signup_embed(signup))

    async def _show_closed(self, signup: _SignUp) -> None:
        """Show that ``signup`` has closed, with its buttons disabled."""
        async with signup.edit_lock:
            if signup.message is None:
                return
            with contextlib.suppress(discord.HTTPException):
                await signup.message.edit(
                    embed=self._signup_embed(signup), view=signup.view
                )

    def _signup_of(self, member_id: int) -> _SignUp | None:
        """The open sign-up, in any server, that the member holds a place in."""
        for signup in self._signups.values():
            if signup.holds(member_id):
                return signup
        return None

    async def join_signup(self, signup: _SignUp, member_id: int) -> str:
        """Add the member to ``signup``, or say why not. Codeforces is asked
        once, whether they have submitted to the contest.
        """
        if not signup.open:
            raise ContestCogError(RATED_VC_CLOSED_TEXT)
        if member_id in signup.joined:
            raise ContestCogError(RATED_VC_JOINED_TEXT)
        if member_id in signup.checking:
            raise ContestCogError(RATED_VC_CHECKING_TEXT)
        if self._signup_of(member_id) is not None:
            raise ContestCogError(RATED_VC_OTHER_SIGNUP_TEXT)
        if len(signup.joined) + len(signup.checking) >= _RATED_VC_MAX_MEMBERS:
            raise ContestCogError(
                RATED_VC_FULL_TEXT.format(limit=_RATED_VC_MAX_MEMBERS)
            )
        name = markdown.code(signup.contest.name)
        if member_id in signup.seen_contest:
            raise ContestCogError(RATED_VC_VISITED_TEXT.format(name=name))
        # Their place is held while they are checked.
        signup.checking.add(member_id)
        try:
            handle = await self.bot.user_db.get_handle(member_id, signup.guild_id)
            if handle is None:
                raise ContestCogError(RATED_VC_NO_HANDLE_TEXT)
            if await self.bot.user_db.get_ongoing_rated_vc_of(str(member_id)):
                raise ContestCogError(RATED_VC_BUSY_TEXT)
            try:
                visited = await cf_common.get_visited_contests([handle])
            except cf.CodeforcesApiError as error:
                raise ContestCogError(RATED_VC_CODEFORCES_TEXT) from error
            if signup.contest.id in visited:
                signup.seen_contest.add(member_id)
                raise ContestCogError(RATED_VC_VISITED_TEXT.format(name=name))
        finally:
            signup.checking.discard(member_id)
        # It may have closed while they were checked.
        if not signup.open:
            raise ContestCogError(RATED_VC_CLOSED_TEXT)
        signup.joined[member_id] = handle
        return f'You joined {name}. It starts <t:{int(signup.closes_at)}:R>.'

    async def leave_signup(self, signup: _SignUp, member_id: int) -> str:
        """Take the member out of ``signup``, or say why not."""
        if not signup.open:
            raise ContestCogError(RATED_VC_CLOSED_TEXT)
        if member_id in signup.checking:
            raise ContestCogError(RATED_VC_CHECKING_TEXT)
        if member_id not in signup.joined:
            raise ContestCogError(RATED_VC_NOT_JOINED_TEXT)
        del signup.joined[member_id]
        return RATED_VC_LEFT_SIGNUP_TEXT

    async def leave_rated_vc(self, vc_id: int, member_id: int) -> str:
        """Take the member out of the rated virtual contest ``vc_id`` before
        its end, or say why not. A contest left with nobody finishes, so that
        no empty standings are posted.
        """
        vc = await self.bot.user_db.get_rated_vc(vc_id)
        if (
            vc is None
            or vc.status != db.RatedVC.ONGOING
            or time.time() >= vc.finish_time
        ):
            raise ContestCogError(RATED_VC_ENDED_TEXT)
        if not await self.bot.user_db.leave_rated_vc(vc_id, str(member_id)):
            raise ContestCogError(RATED_VC_NOT_IN_TEXT)
        if not await self.bot.user_db.get_rated_vc_user_ids(vc_id):
            await self.bot.user_db.finish_rated_vc(vc_id)
        return RATED_VC_LEFT_TEXT

    async def _run_signup(self, signup: _SignUp) -> None:
        """Start ``signup``'s contest once the sign-up time has passed."""
        await asyncio.sleep(_RATED_VC_SIGNUP_TIME)
        try:
            await self._start_rated_vc(signup)
        except Exception:
            self.logger.warning(
                f'The rated virtual contest of server {signup.guild_id} failed '
                'to start.',
                exc_info=True,
            )

    async def _start_rated_vc(self, signup: _SignUp) -> None:
        """Close ``signup``, and start its contest for those who joined. A
        member who is in another contest by now is left out.
        """
        if not signup.open:
            return
        signup.open = False
        if self._signups.get(signup.guild_id) is signup:
            del self._signups[signup.guild_id]
        if signup.view is not None:
            for item in signup.view.children:
                item.disabled = True
            signup.view.stop()
        contest = signup.contest
        name = markdown.code(contest.name)
        joined = dict(signup.joined)
        if not joined:
            await self._show_closed(signup)
            await signup.channel.send(
                embed=discord_common.embed_neutral(
                    RATED_VC_NOBODY_TEXT.format(name=name)
                )
            )
            return
        start_time = time.time()
        finish_time = start_time + contest.durationSeconds + _RATED_VC_EXTRA_TIME
        left_out: list[int] = []
        vc_id = None
        while joined:
            try:
                vc_id = await self.bot.user_db.create_rated_vc(
                    contest.id, start_time, finish_time, signup.guild_id, list(joined)
                )
                break
            except db.RatedVcBusyError as error:
                busy = [int(user_id) for user_id in error.user_ids]
                if not busy or not set(busy) <= joined.keys():
                    raise
                left_out += busy
                for member_id in busy:
                    del joined[member_id]
        # Only now: until the contest is stored, ;ratedvc leave wouldn't find
        # its members.
        await self._show_closed(signup)
        if vc_id is None:
            await signup.channel.send(
                embed=discord_common.embed_alert(
                    RATED_VC_ALL_BUSY_TEXT.format(name=name)
                )
            )
            return
        lines = [
            markdown.link(handle, cf.PROFILE_BASE_URL + handle)
            for handle in joined.values()
        ]
        if left_out:
            mentions = ' '.join(f'<@{member_id}>' for member_id in left_out)
            lines.append(
                f'\nLeft out, as they are in another rated virtual contest: {mentions}'
            )
        embed = discord_common.cf_color_embed(
            title=f'Starting {markdown.escape(contest.name)} for:',
            description='\n'.join(lines),
            url=contest.url,
        )
        await signup.channel.send(embed=embed)
        start_text = RATED_VC_START_TEXT.format(minutes=_RATED_VC_EXTRA_TIME // 60)
        embed = discord_common.embed_alert(
            f'You have {int(finish_time - start_time) // 60}'
            f' minutes to finish the contest!\n{start_text}'
        )
        embed.set_footer(text='Good luck, and have fun!')
        view = RatedVcLeaveView(self, vc_id, finish_time=finish_time)
        self.leave_views.add(view)
        # Only those who joined are pinged.
        view.message = await signup.channel.send(
            ' '.join(f'<@{member_id}>' for member_id in joined),
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[discord.Object(member_id) for member_id in joined],
            ),
        )

    async def _make_vc_rating_changes_embed(
        self, guild: discord.Guild, contest_id: int, change_by_handle: dict[str, Any]
    ) -> discord.Embed:
        """Make an embed containing a list of rank changes and rating changes for ratedvc participants."""  # noqa: E501
        contest = self.bot.cf_cache.contest_cache.get_contest(contest_id)
        user_id_handle_pairs = await self.bot.user_db.get_handles_for_guild(guild.id)
        member_handle_pairs = [
            (guild.get_member(int(user_id)), handle)
            for user_id, handle in user_id_handle_pairs
        ]
        member_change_pairs = [
            (member, change_by_handle[handle])
            for member, handle in member_handle_pairs
            if member is not None and handle in change_by_handle
        ]

        member_change_pairs.sort(key=lambda pair: pair[1].newRating, reverse=True)
        rank_to_role = {role.name: role for role in guild.roles}

        def rating_to_displayable_rank(rating: int) -> str:
            rank = cf.rating2rank(rating).title
            role = rank_to_role.get(rank)
            return role.mention if role else rank

        rank_changes_str = []
        for member, change in member_change_pairs:
            if len(await self.bot.user_db.get_vc_rating_history(member.id)) == 1:
                # If this is the user's first rated contest.
                old_role = 'Unrated'
            else:
                old_role = rating_to_displayable_rank(change.oldRating)
            new_role = rating_to_displayable_rank(change.newRating)
            if new_role != old_role:
                rank_change_str = f'{member.mention} {markdown.link(change.handle, cf.PROFILE_BASE_URL + change.handle)}: {old_role} \N{LONG RIGHTWARDS ARROW} {new_role}'  # noqa: E501
                rank_changes_str.append(rank_change_str)

        member_change_pairs.sort(
            key=lambda pair: pair[1].newRating - pair[1].oldRating, reverse=True
        )
        rating_changes_str = []
        for member, change in member_change_pairs:
            delta = change.newRating - change.oldRating
            rating_change_str = f'{member.mention} {markdown.link(change.handle, cf.PROFILE_BASE_URL + change.handle)}: {change.oldRating} \N{HORIZONTAL BAR} **{delta:+}** \N{LONG RIGHTWARDS ARROW} {change.newRating}'  # noqa: E501
            rating_changes_str.append(rating_change_str)

        desc = '\n'.join(rank_changes_str) or 'No rank changes'
        embed = discord_common.cf_color_embed(
            title=markdown.escape(contest.name), url=contest.url, description=desc
        )
        embed.set_author(name='Virtual contest results')
        embed.add_field(
            name='Rating changes',
            value='\n'.join(rating_changes_str) or 'No rating changes',
            inline=False,
        )
        return embed

    async def _find_vc_participations(
        self, vc: Any, handles: Sequence[str | None]
    ) -> dict[str, virtual.VirtualParticipation]:
        """The participations in the rated virtual contest ``vc`` of the
        members with ``handles``, by handle.

        A member's participation is their virtual one, on their own, that
        started from _RATED_VC_EXTRA_TIME before the rated virtual contest
        until it finished, with the submissions made by then: a member who
        started late has a shorter contest. A member without a handle, or
        whose handle Codeforces doesn't know, took no part.
        """
        participations = {}
        for handle in handles:
            if handle is None:
                continue
            try:
                submissions = await cf.contest.status(
                    contest_id=vc.contest_id, handle=handle
                )
            except (cf.HandleNotFoundError, cf.HandleInvalidError) as error:
                self.logger.info(
                    f'Rated virtual contest {vc.id}: {handle} took no part. {error!r}'
                )
                continue
            in_time = [
                submission
                for submission in submissions
                if submission.creationTimeSeconds <= vc.finish_time
            ]
            participation = virtual.find_participation(
                in_time,
                handle,
                earliest=vc.start_time - _RATED_VC_EXTRA_TIME,
                latest=vc.finish_time,
            )
            if participation is not None:
                participations[handle] = participation
        return participations

    @staticmethod
    def _get_vc_delta(ranklist: rl.Ranklist, handle: str | None) -> int | None:
        """The rating change of ``handle`` in a rated virtual contest's
        ranklist, or None if they took no part.
        """
        if handle is None:
            return None
        try:
            return ranklist.get_delta(handle)
        except rl.HandleNotPresentError:
            return None

    async def _watch_rated_vc(self, vc_id: int) -> None:
        """Post the standings of the rated virtual contest ``vc_id``, or once it
        has ended and its submissions are judged, finish it: save its members'
        new ratings, then post them.

        If its channel is gone, it waits for it until _RATED_VC_GRACE_TIME after
        the end, then finishes without a post.
        """
        vc = await self.bot.user_db.get_rated_vc(vc_id)
        # Read before the submissions are fetched, so that it never finishes on
        # submissions fetched before its end.
        now = time.time()
        channel_id = await self.bot.user_db.get_rated_vc_channel(vc.guild_id)
        channel = None if channel_id is None else self.bot.get_channel(int(channel_id))
        if channel is None and now < vc.finish_time + _RATED_VC_GRACE_TIME:
            # Not in discord.py's cache yet, or gone: the next tick tries again.
            self.logger.info(f'Rated virtual contest {vc_id} has no channel yet.')
            return
        member_ids = await self.bot.user_db.get_rated_vc_user_ids(vc_id)
        handles = [
            await self.bot.user_db.get_handle(member_id, int(vc.guild_id))
            for member_id in member_ids
        ]
        participations = await self._find_vc_participations(vc, handles)
        handle_to_member_id = {
            handle: member_id
            for handle, member_id in zip(handles, member_ids, strict=True)
            if handle is not None
        }
        ranklist = await self.bot.cf_cache.ranklist_cache.generate_vc_ranklist(
            vc.contest_id, handle_to_member_id, participations
        )
        handles_shown = list(handle_to_member_id)

        running_subs_flag = any(
            participation.pending for participation in participations.values()
        )
        if channel is None:
            # Gone for good: it finishes all the same once every submission
            # is judged, as its members can't start another meanwhile.
            if not running_subs_flag:
                await self._finish_rated_vc(vc_id, ranklist, handles, member_ids)
                self.logger.warning(
                    f'Rated virtual contest {vc_id} finished without a post: its '
                    'channel is gone.'
                )
            return
        if running_subs_flag:
            msg = 'Some submissions are still being judged'
            await channel.send(
                embed=discord_common.embed_alert(msg),
                delete_after=_WATCHING_RATED_VC_WAIT_TIME,
            )
        if now < vc.finish_time or running_subs_flag:
            # Display current standings
            await channel.send(
                embed=self._make_contest_embed_for_vc_ranklist(
                    ranklist, vc.start_time, vc.finish_time
                ),
                delete_after=_WATCHING_RATED_VC_WAIT_TIME,
            )
            await self._show_ranklist(
                channel,
                vc.contest_id,
                handles_shown,
                ranklist=ranklist,
                vc=True,
                delete_after=_WATCHING_RATED_VC_WAIT_TIME,
            )
            return
        rating_change_by_handle = await self._finish_rated_vc(
            vc_id, ranklist, handles, member_ids
        )
        await channel.send(
            embed=await self._make_vc_rating_changes_embed(
                channel.guild, vc.contest_id, rating_change_by_handle
            )
        )
        await self._show_ranklist(
            channel, vc.contest_id, handles_shown, ranklist=ranklist, vc=True
        )

    async def _finish_rated_vc(
        self,
        vc_id: int,
        ranklist: rl.Ranklist,
        handles: Sequence[str | None],
        member_ids: Sequence[str],
    ) -> dict[str, Any]:
        """Finish the rated virtual contest ``vc_id``, in one transaction: save
        the new ratings that its members, with ``handles``, earned in
        ``ranklist``, and take out those who took no part. Returns the rating
        changes saved, by handle.

        Members whose rating an earlier finish saved keep it, as a change
        counts once, and are left out of what it returns.
        """
        deltas = {
            member_id: self._get_vc_delta(ranklist, handle)
            for handle, member_id in zip(handles, member_ids, strict=True)
        }
        saved = await self.bot.user_db.record_rated_vc_results(vc_id, deltas)
        RatingChange = namedtuple('RatingChange', 'handle oldRating newRating')
        return {
            handle: RatingChange(handle, *saved[member_id])
            for handle, member_id in zip(handles, member_ids, strict=True)
            if member_id in saved
        }

    @tasks.task_spec(
        name='WatchRatedVCs',
        waiter=tasks.Waiter.fixed_delay(_WATCHING_RATED_VC_WAIT_TIME),
    )
    async def _watch_rated_vcs_task(self, _: Any) -> None:
        ongoing_rated_vcs = await self.bot.user_db.get_ongoing_rated_vc_ids()
        if ongoing_rated_vcs is None:
            return
        # Forget the contests that have finished.
        ongoing = set(ongoing_rated_vcs)
        self._rated_vc_errors = {
            vc_id: error
            for vc_id, error in self._rated_vc_errors.items()
            if vc_id in ongoing
        }
        self._overdue_rated_vcs &= ongoing
        for rated_vc_id in ongoing_rated_vcs:
            # One contest's failure mustn't hold the others back. Codeforces
            # fails now and then, and the next tick tries again.
            try:
                await self._watch_rated_vc(rated_vc_id)
            except cf.CodeforcesApiError as error:
                self._rated_vc_errors[rated_vc_id] = repr(error)
                self.logger.info(
                    f'Rated virtual contest {rated_vc_id} not updated. {error!r}'
                )
            except Exception as error:
                self._rated_vc_errors[rated_vc_id] = repr(error)
                self.logger.warning(
                    f'Rated virtual contest {rated_vc_id} not updated. {error!r}',
                    exc_info=True,
                )
            else:
                self._rated_vc_errors.pop(rated_vc_id, None)
            await self._warn_if_overdue(rated_vc_id)

    async def _warn_if_overdue(self, vc_id: int) -> None:
        """Warn, once, if the rated virtual contest ``vc_id`` hasn't finished
        _RATED_VC_GRACE_TIME after its end, naming the error that last stopped
        it, if one did.
        """
        if vc_id in self._overdue_rated_vcs:
            return
        vc = await self.bot.user_db.get_rated_vc(vc_id)
        if (
            vc.status != db.RatedVC.ONGOING
            or time.time() < vc.finish_time + _RATED_VC_GRACE_TIME
        ):
            return
        self._overdue_rated_vcs.add(vc_id)
        error = self._rated_vc_errors.get(vc_id)
        last = '' if error is None else f'; the last error: {error}'
        self.logger.warning(
            f'Rated virtual contest {vc_id} has not finished an hour after its '
            f'end{last}'
        )

    @commands.hybrid_command(brief='Take a member out of their rated virtual contest')
    @app_commands.describe(
        user='The member to take out of the rated virtual contest they are in'
    )
    async def _unregistervc(self, ctx: commands.Context, user: discord.Member) -> None:
        """Take a member out of the rated virtual contest they are in, if this
        server started it, so that it doesn't change their rating.

        Examples:
            /_unregistervc user:@alice
            ;_unregistervc @alice
        """
        # Only this server's: another server's contest is its own to manage.
        if not await self.bot.user_db.leave_ongoing_rated_vc(
            str(user.id), ctx.guild.id
        ):
            raise ContestCogError(
                f"{user.mention} isn't in a rated virtual contest of this server."
            )
        await ctx.send(
            embed=discord_common.embed_success(
                f'Took {user.mention} out of their rated virtual contest.'
            )
        )

    @commands.hybrid_command(
        brief='Make this channel the rated virtual contest channel'
    )
    async def set_ratedvc_channel(self, ctx: commands.Context) -> None:
        """Make this channel the one where ;ratedvc starts rated virtual
        contests and posts their standings. Choose a bot channel other than
        the staff channel: ;ratedvc works only in bot channels, and members
        can't read the staff channel.

        Examples:
            /set_ratedvc_channel
            ;set_ratedvc_channel
        """
        if isinstance(ctx.channel, discord.Thread):
            raise ContestCogError(discord_common.NOT_IN_A_THREAD_MESSAGE)
        await self.bot.user_db.set_rated_vc_channel(ctx.guild.id, ctx.channel.id)
        lines = [RATED_VC_CHANNEL_SET_TEXT]
        warning = self._ratedvc_warning(ctx.channel, ctx.guild.id)
        if warning is not None:
            lines.append(warning)
        await ctx.send(embed=discord_common.embed_success('\n\n'.join(lines)))

    def _ratedvc_warning(self, channel: Any, guild_id: int) -> str | None:
        """Why members can't use ;ratedvc in ``channel``, or None if they can.

        The access rules let it work in bot channels and in the staff channel,
        which members can't read. Without an access service, it works in
        every channel.
        """
        access = getattr(self.bot, 'access', None)
        if access is None:
            return None
        spot = access.spot(channel, guild_id, slash=False)
        place = spot.channel_id
        if place is not None and place == spot.staff_channel:
            return RATED_VC_STAFF_WARNING.format(channel=channel.mention)
        if place is not None and place in spot.bot_channels:
            return None
        return RATED_VC_WARNING.format(channel=channel.mention)

    @commands.hybrid_command(brief='Show the rated virtual contest channel')
    async def get_ratedvc_channel(self, ctx: commands.Context) -> None:
        """Show the channel where ;ratedvc starts rated virtual contests and
        posts their standings.

        Examples:
            /get_ratedvc_channel
            ;get_ratedvc_channel
        """
        channel_id = await self.bot.user_db.get_rated_vc_channel(ctx.guild.id)
        channel = ctx.guild.get_channel(channel_id)
        if channel is None:
            raise ContestCogError('There is no rated virtual contest channel.')
        embed = discord_common.embed_success('Rated virtual contest channel')
        embed.add_field(name='Channel', value=channel.mention)
        await ctx.send(embed=embed)

    @commands.hybrid_command(
        brief="List this server's members by rated virtual contest rating"
    )
    async def vcratings(self, ctx: commands.Context) -> None:
        """List this server's members by their rated virtual contest rating,
        highest first. Members who haven't finished a rated virtual contest
        aren't listed.

        Examples:
            /vcratings
            ;vcratings
        """
        users = []
        # Finding every member can take longer than the 3 seconds a slash
        # command has to answer, so typing defers the answer first.
        async with ctx.typing():
            # Only rated members: those who finished a rated vc.
            rated = await self.bot.user_db.get_vc_ratings_for_guild(ctx.guild.id)
            for member_id, handle, rating in rated:
                try:
                    member = await self.member_converter.convert(ctx, str(member_id))
                except commands.MemberNotFound:
                    continue  # left, before the bot marked their handle so
                users.append((member, handle, rating))
        users.sort(key=lambda user: -user[2])

        _PER_PAGE = 10

        def make_page(chunk: Sequence[Any], page_num: int) -> tuple[str, discord.Embed]:
            style = table.Style('{:>}  {:<}  {:<}  {:<}')
            t = table.Table(style)
            t += table.Header('#', 'Name', 'Handle', 'Rating')
            t += table.Line()
            for index, (member, handle, rating) in enumerate(chunk):
                rating_str = f'{rating} ({cf.rating2rank(rating).title_abbr})'
                t += table.Data(
                    _PER_PAGE * page_num + index,
                    member.display_name,
                    handle,
                    rating_str,
                )

            table_str = markdown.code_block(str(t))
            embed = discord_common.cf_color_embed(description=table_str)
            return 'Virtual contest ratings', embed

        if not users:
            raise ContestCogError(
                'Nobody in this server has a rated virtual contest rating yet.'
            )

        pages = [
            make_page(chunk, k)
            for k, chunk in enumerate(paginator.chunkify(users, _PER_PAGE))
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='Plot the rated virtual contest ratings of up to 5 members',
        usage='[members...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def vcrating(self, ctx: commands.Context, *members: discord.Member) -> None:
        """Plot the rated virtual contest ratings of up to 5 members over time,
        or yours if you name nobody.

        Examples:
            ;vcrating
            ;vcrating @alice @bob
        """
        assert isinstance(ctx.author, discord.Member)
        members = tuple(dict.fromkeys(members)) or (ctx.author,)
        if len(members) > 5:
            raise ContestCogError('Name at most 5 members.')
        plot_data = defaultdict(list)  # by member ID

        min_rating = 1100
        max_rating = 1800

        for member in members:
            rating_history = await self.bot.user_db.get_vc_rating_history(member.id)
            if not rating_history:
                raise ContestCogError(
                    f"{member.mention} hasn't finished a rated virtual contest yet."
                )
            for vc_id, rating in rating_history:
                vc = await self.bot.user_db.get_rated_vc(vc_id)
                date = dt.datetime.fromtimestamp(vc.finish_time)
                plot_data[member.id].append((date, rating))
                min_rating = min(min_rating, rating)
                max_rating = max(max_rating, rating)

        plt.clf()
        # plot at least from mid gray to mid purple
        for rating_data in plot_data.values():
            x, y = zip(*rating_data, strict=False)
            plt.plot(
                x,
                y,
                linestyle='-',
                marker='o',
                markersize=4,
                markerfacecolor='white',
                markeredgewidth=0.5,
            )

        gc.plot_rating_bg(cf.RATED_RANKS)
        plt.gcf().autofmt_xdate()

        plt.ylim(min_rating - 100, max_rating + 200)
        labels = [
            gc.StrWrap(f'{member.display_name} ({plot_data[member.id][-1][1]})')
            for member in members
        ]
        plt.legend(labels, loc='upper left', prop=gc.fontprop)

        discord_file = gc.get_current_figure_as_file()
        embed = discord_common.cf_color_embed(title='Virtual contest ratings')
        discord_common.attach_image(embed, discord_file)
        discord_common.set_author_footer(embed, ctx.author)
        await ctx.send(embed=embed, file=discord_file)

    @discord_common.send_error_if(
        ContestCogError,
        rl.RanklistError,
        CacheError,
        cf_common.ResolveHandleError,
    )
    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Contests(bot))
