import asyncio
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tle.access.cog import RATED_VC_STAFF_WARNING, RATED_VC_WARNING
from tle.util import (
    bot_roles,
    codeforces_api as cf,
    codeforces_common as cf_common,
    db,
    discord_common,
    graph_common as gc,
    hybrid,
    markdown,
    paginator,
    ranklist as rl,
    standings,
    table,
    tasks,
)
from tle.util.cache import CacheError, ContestNotFound
from tle.util.context import GuildContext
from tle.util.ranklist import virtual
from tle.util.standings import ContestCogError

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

_WATCHING_RATED_VC_WAIT_TIME = 5 * 60  # seconds
_RATED_VC_EXTRA_TIME = 10 * 60  # seconds
# How long after its end a rated virtual contest waits for its channel, if the
# channel is gone, and after which one still unfinished is warned of.
_RATED_VC_GRACE_TIME = 60 * 60  # seconds
_MIN_RATED_CONTESTANTS_FOR_RATED_VC = 50
# The characters kept free in a message of rated virtual contest results or
# standings, for its footer or a note.
_RESULTS_FOOTER_ROOM = 100
# The most messages read in a rated virtual contest's channel, to find
# which parts of its results are there, and from how long before its end, as
# the bot's clock and Discord's may differ.
_RESULTS_HISTORY_LIMIT = 1000
_RESULTS_HISTORY_MARGIN = 10 * 60  # seconds
# How long a rated virtual contest's sign-up stays open, and how many members
# may join it: each costs a Codeforces request every 5 minutes while it runs.
_RATED_VC_SIGNUP_TIME = 5 * 60  # seconds
_RATED_VC_MAX_MEMBERS = 25
RATED_VC_CHANNEL_SET_TEXT = 'This is now the rated virtual contest channel.'
VC_RANKLIST_NOTE = (
    "Scored from members' virtual submissions, and ranked among the contestants "
    'Codeforces lists publicly.'
)
RATED_VC_START_TEXT = (
    'Start it on Codeforces as a virtual contest, on your own, within {minutes} '
    'minutes. Leaving costs nothing until its first standings; after, it still '
    'rates you, on what you had sent when you left.'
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
RATED_VC_LEFT_TEXT = (
    "You left the rated virtual contest before its standings were posted, so it won't "
    'change your rating.'
)
RATED_VC_LEFT_LATE_TEXT = (
    'You left the rated virtual contest. Its standings were posted already, so it '
    "still rates you, on what you had sent by now, and you can't join another until "
    'it ends.'
)
RATED_VC_ALREADY_LEFT_TEXT = (
    'You left this rated virtual contest already. It still rates you, on what you '
    'had sent by then.'
)
# The footer of each message of a rated virtual contest's results, by which a
# retry finds the parts already posted.
RATED_VC_RESULTS_FOOTER = (
    'Rated virtual contest #{vc_id} \N{MIDDLE DOT} part {part}/{parts}'
)
_RESULTS_FOOTER_RE = re.compile(
    r'Rated virtual contest #(?P<vc_id>\d+) \N{MIDDLE DOT} part (?P<part>\d+)/\d+'
)
RATED_VC_JUDGING_TEXT = 'Some submissions are still being judged.'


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

    def __init__(self, cog: 'RatedVc', signup: _SignUp) -> None:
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
    """The Leave button under the start of a rated virtual contest, which
    does what ;ratedvc leave does (see RatedVc.leave_rated_vc). It counts as
    ratedvc leave for the access rules, and times out when the contest ends;
    ;ratedvc leave works after a restart too.
    """

    def __init__(self, cog: 'RatedVc', vc_id: int, *, finish_time: float) -> None:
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
        discord_common.disable_items(self)
        if self.message is not None:
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)


class RatedVc(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot
        self.member_converter: commands.MemberConverter = commands.MemberConverter()
        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)
        # The last error that kept each rated virtual contest from being
        # updated, as its repr, and those warned of for not finishing in time.
        self._rated_vc_errors: dict[int, str] = {}
        self._overdue_rated_vcs: set[int] = set()
        # The rated virtual contests whose results are late, and those whose
        # channel couldn't be read, each warned of once.
        self._late_results: set[int] = set()
        self._unreadable_vc_channels: set[int] = set()
        # The open sign-up of each server, at most one, and the Leave buttons
        # of the contests that started since the cog loaded.
        self._signups: dict[int, _SignUp] = {}
        self.leave_views: set[RatedVcLeaveView] = set()

    async def cog_unload(self) -> None:
        assert isinstance(self._watch_rated_vcs_task, tasks.Task)
        await self._watch_rated_vcs_task.stop()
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
    async def on_ready(self) -> None:
        assert isinstance(self._watch_rated_vcs_task, tasks.Task)
        if not self._watch_rated_vcs_task.running:
            self._watch_rated_vcs_task.start()

    def _make_vc_standings_embeds(
        self,
        vc: db.RatedVcRow,
        ranklist: Any,
        handles: list[str],
        *,
        now: float,
        judging: bool,
        final: bool,
        left: frozenset[str] = frozenset(),
    ) -> list[discord.Embed]:
        """The standings of the rated virtual contest ``vc``, for one message: a
        heading, then a page of rows per embed. Pages that Discord's limits
        leave no room for are left out, and the heading says so. The members
        whose handles, in lower case, are in ``left`` are marked as having left.
        """
        contest = ranklist.contest
        heading = discord.Embed(title=markdown.escape(contest.name), url=contest.url)
        heading.set_author(
            name='Final standings' if final else 'Virtual contest standings'
        )
        if not final:
            en = '\N{EN SPACE}'
            elapsed = cf_common.pretty_time_format(now - vc.start_time, shorten=True)
            remaining = cf_common.pretty_time_format(
                max(0, vc.finish_time - now), shorten=True
            )
            msg = f'{elapsed} elapsed{en}|{en}{remaining} remaining'
            heading.add_field(name='Tick tock', value=msg, inline=False)
        rows = standings.standing_rows(ranklist, handles, virtual_only=True)
        notes = []
        if judging:
            notes.append(RATED_VC_JUDGING_TEXT)
        if not rows:
            notes.append(
                'None of these handles are in the standings of '
                f'{markdown.code(contest.name)}.'
            )
        heading.description = '\n'.join(notes) or None
        heading.set_footer(text=f'{VC_RANKLIST_NOTE}\nUpdated')
        heading.timestamp = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        # Each page is an embed's description, which holds 4096 characters.
        pages = standings.standings_pages(
            contest, ranklist, rows, left=left, limit=discord_common.DESCRIPTION_LIMIT
        )
        embeds = [heading, *(discord.Embed(description=page.content) for page in pages)]
        room = discord_common.EMBED_LIMIT - _RESULTS_FOOTER_ROOM
        while len(embeds) > 1 and (
            len(embeds) > discord_common.EMBEDS_PER_MESSAGE
            or sum(len(embed) for embed in embeds) > room
        ):
            embeds.pop()
        shown = len(embeds) - 1
        if shown < len(pages):
            # Pages hold different numbers of rows, where some are wider.
            top = sum(page.rows for page in pages[:shown])
            heading.add_field(
                name='Shown', value=f'The top {top} of {len(rows)}.', inline=False
            )
        discord_common.set_same_cf_color(embeds)
        return embeds

    async def _show_vc_standings(
        self, vc: db.RatedVcRow, channel: Any, embeds: list[discord.Embed]
    ) -> None:
        """Show ``embeds`` in the standings message of the rated virtual contest
        ``vc``: the one posted before, edited, or else a new one.
        """
        if vc.standings_message_id is not None:
            message = channel.get_partial_message(vc.standings_message_id)
            try:
                await message.edit(content=None, embeds=embeds)
                return
            except discord.NotFound:
                pass  # deleted: post it again
        message = await channel.send(embeds=embeds)
        await self.bot.user_db.rated_vcs.set_rated_vc_standings_message(
            vc.id, message.id
        )

    # The cooldowns of ratedvc and vcrating count a use only once the
    # command's arguments are parsed, and a refusal that comes before any
    # request to Codeforces gives the use back: a mistake costs no wait.
    @hybrid.prefix_group(
        brief='Post a sign-up for a rated virtual contest',
        usage='<contest_id>',
        invoke_without_command=True,
        cooldown_after_parsing=True,
        help=f"""Post a sign-up for a rated virtual contest: a past Codeforces
        contest, replayed by the members who join. Members take part by pressing
        Join under it, at most {_RATED_VC_MAX_MEMBERS}, and leave with its Leave
        button or ;ratedvc leave. After {_RATED_VC_SIGNUP_TIME // 60} minutes it
        starts for those who joined, and lasts as long as the contest, plus
        {_RATED_VC_EXTRA_TIME // 60} minutes to start it on Codeforces. Leaving
        costs nothing until its first standings; after, it still rates you, on
        what you had sent when you left. It must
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
        self, ctx: GuildContext, contest_id: int, *, members: str = ''
    ) -> None:
        ratedvc_channel_id = await self.bot.user_db.rated_vcs.get_rated_vc_channel(
            ctx.guild.id
        )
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
        contest = standings.get_contest(self.bot, ctx, contest_id)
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
    async def ratedvc_leave(self, ctx: GuildContext) -> None:
        """Leave this server's sign-up that you joined, or the rated virtual
        contest of this server that you are in. Until its first standings, it
        then doesn't change your rating. After, it still rates you, on what
        you had sent when you left, and you can't join another until it ends.
        Once the contest has ended, you can't leave it.

        Examples:
            ;ratedvc leave
        """
        signup = self._signups.get(ctx.guild.id)
        if signup is not None and signup.holds(ctx.author.id):
            text = await self.leave_signup(signup, ctx.author.id)
            await ctx.send(embed=discord_common.embed_success(text))
            await self.refresh_signup(signup)
            return
        vc = await self.bot.user_db.rated_vcs.get_ongoing_rated_vc_of(ctx.author.id)
        if vc is None or vc.guild_id != ctx.guild.id:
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
            handle = await self.bot.user_db.handles.get_handle(
                member_id, signup.guild_id
            )
            if handle is None:
                raise ContestCogError(RATED_VC_NO_HANDLE_TEXT)
            if await self.bot.user_db.rated_vcs.get_ongoing_rated_vc_of(member_id):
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
        """The member leaves the rated virtual contest ``vc_id`` before its
        end, or is told why not.

        Before its first standings, they are taken out, so that it doesn't
        rate them, and a contest left with nobody finishes, so that no empty
        standings are posted. After, it still rates them, on what they had
        sent by then: else a member losing near the end could leave and never
        lose rating. A contest that everyone has left so finishes at the next
        watch (see _watch_rated_vc).
        """
        now = time.time()
        vc = await self.bot.user_db.rated_vcs.get_rated_vc(vc_id)
        if vc is None or vc.status != db.RatedVC.ONGOING or now >= vc.finish_time:
            raise ContestCogError(RATED_VC_ENDED_TEXT)
        left = await self.bot.user_db.rated_vcs.leave_rated_vc(
            vc_id, member_id, now=now
        )
        if left is db.RatedVcLeave.NOT_IN:
            raise ContestCogError(RATED_VC_NOT_IN_TEXT)
        if left is db.RatedVcLeave.ALREADY_LEFT:
            raise ContestCogError(RATED_VC_ALREADY_LEFT_TEXT)
        if left is db.RatedVcLeave.LATE:
            return RATED_VC_LEFT_LATE_TEXT
        if not await self.bot.user_db.rated_vcs.get_rated_vc_user_ids(vc_id):
            await self.bot.user_db.rated_vcs.finish_rated_vc(vc_id)
            await self._remove_vc_standings(vc_id)
        return RATED_VC_LEFT_TEXT

    async def _stored_vc(self, vc_id: int) -> db.RatedVcRow:
        """Rated virtual contest ``vc_id``, an id read from the database: the
        bot never deletes a rated virtual contest.
        """
        vc = await self.bot.user_db.rated_vcs.get_rated_vc(vc_id)
        assert vc is not None, f'Rated virtual contest {vc_id} is gone'
        return vc

    async def _remove_vc_standings(self, vc_id: int) -> None:
        """Delete the standings message of the rated virtual contest ``vc_id``,
        which ended with nobody in it, so that no stale standings stay. Its
        members all left before its first standings, but a watch may have
        posted them meanwhile.
        """
        vc = await self._stored_vc(vc_id)
        if vc.standings_message_id is None:
            return
        channel_id = await self.bot.user_db.rated_vcs.get_rated_vc_channel(vc.guild_id)
        channel = discord_common.message_channel(
            None if channel_id is None else self.bot.get_channel(channel_id)
        )
        if channel is None:
            return
        # Leaving matters more than tidying up.
        with contextlib.suppress(discord.HTTPException):
            await channel.get_partial_message(vc.standings_message_id).delete()

    async def _run_signup(self, signup: _SignUp) -> None:
        """Start ``signup``'s contest once the sign-up time has passed."""
        # Background work, though ;ratedvc started it: it waits its turn for
        # Codeforces however long the queue, as nobody waits for an answer.
        cf.calls_in_background()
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
            discord_common.disable_items(signup.view)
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
                vc_id = await self.bot.user_db.rated_vcs.create_rated_vc(
                    contest.id, start_time, finish_time, signup.guild_id, list(joined)
                )
                break
            except db.RatedVcBusyError as error:
                busy = error.user_ids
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

    async def _make_vc_results_parts(
        self, vc: db.RatedVcRow, guild: discord.Guild, rows: Sequence[db.RatedVcResult]
    ) -> list[list[discord.Embed]]:
        """The results of the rated virtual contest ``vc``, from ``rows`` of
        get_rated_vc_results: its members' rank changes and rating changes, in
        as many messages as Discord's limits need, each a list of embeds whose
        last one's footer names the contest and the part.

        Members who left the server, or have no handle in it, are left out.
        The order is fixed, so that a retry makes the same parts.
        """
        try:
            contest = self.bot.cf_cache.contest_cache.get_contest(vc.contest_id)
            name, url = contest.name, contest.url
        except ContestNotFound:
            name = f'Contest {vc.contest_id}'
            url = f'{cf.CONTEST_BASE_URL}{vc.contest_id}'
        changes = []
        for row in rows:
            member = guild.get_member(row.user_id)
            if member is None or row.handle is None:
                continue
            old = db.DEFAULT_VC_RATING if row.old_rating is None else row.old_rating
            first = row.old_rating is None
            changes.append((member, row.handle, old, row.new_rating, first))

        # The roles that rank updates give: the same choice everywhere.
        roles = await bot_roles.rank_roles(guild, self.bot.user_db, adopt=False)

        def displayable_rank(rating: int) -> str:
            return bot_roles.rank_mention(roles, cf.rating2rank(rating).title)

        def who(member: discord.Member, handle: str) -> str:
            link = markdown.link(handle, cf.PROFILE_BASE_URL + handle)
            return f'{member.mention} {link}'

        arrow = '\N{LONG RIGHTWARDS ARROW}'
        rank_lines = []
        for member, handle, old, new, first in sorted(
            changes, key=lambda change: (-change[3], change[1], change[0].id)
        ):
            old_rank = 'Unrated' if first else displayable_rank(old)
            new_rank = displayable_rank(new)
            if new_rank != old_rank:
                rank_lines.append(
                    f'{who(member, handle)}: {old_rank} {arrow} {new_rank}'
                )
        rating_lines = []
        for member, handle, old, new, _ in sorted(
            changes, key=lambda change: (change[2] - change[3], change[1], change[0].id)
        ):
            rating_lines.append(
                f'{who(member, handle)}: {old} \N{HORIZONTAL BAR} '
                f'**{new - old:+}** {arrow} {new}'
            )

        title = markdown.escape(name)
        first_embed = discord.Embed(title=title, url=url)
        first_embed.set_author(name='Virtual contest results')
        pages = discord_common.embed_pages(
            first_embed,
            [
                ('Rank changes', rank_lines or ['No rank changes']),
                ('Rating changes', rating_lines or ['No rating changes']),
            ],
            lambda: discord.Embed(title=f'{title}, continued', url=url),
            footer_room=_RESULTS_FOOTER_ROOM,
        )
        discord_common.set_same_cf_color(pages)
        parts = discord_common.embed_batches(
            pages, characters=discord_common.EMBED_LIMIT - _RESULTS_FOOTER_ROOM
        )
        for number, part in enumerate(parts, start=1):
            part[-1].set_footer(
                text=RATED_VC_RESULTS_FOOTER.format(
                    vc_id=vc.id, part=number, parts=len(parts)
                )
            )
        return parts

    async def _posted_result_parts(
        self, vc: db.RatedVcRow, channel: Any, count: int
    ) -> set[int] | None:
        """The parts, of ``count``, of the results of the rated virtual contest
        ``vc`` that the bot has posted in ``channel`` since about the contest's
        end, by number; None if too many messages came since to tell.
        """
        after = dt.datetime.fromtimestamp(
            vc.finish_time - _RESULTS_HISTORY_MARGIN, dt.timezone.utc
        )
        me = self.bot.user
        assert me is not None  # logged in, as it reads the channel
        found: set[int] = set()
        seen = 0
        async for message in channel.history(
            limit=_RESULTS_HISTORY_LIMIT + 1, after=after
        ):
            seen += 1
            if seen > _RESULTS_HISTORY_LIMIT:
                return None
            if message.author.id != me.id:
                continue
            for embed in message.embeds:
                match = _RESULTS_FOOTER_RE.fullmatch(embed.footer.text or '')
                if match is not None and int(match['vc_id']) == vc.id:
                    found.add(int(match['part']))
            if len(found) >= count:
                break  # the oldest come first: all are there
        return found

    async def _post_rated_vc_results(self, vc_id: int, channel: Any) -> None:
        """Post the results of the finished rated virtual contest ``vc_id`` in
        ``channel``, unless they are posted already.

        Before its first message, the post is marked started, with its parts
        and its channel; after its last, it is marked done. A post that was
        started sends the same parts again, only those it can't find in the
        channel. If the channel can't be read, it sends nothing and waits; if
        too many messages came since to tell, it gives up. So no part is ever
        posted twice.
        """
        vc = await self._stored_vc(vc_id)
        posted: set[int] = set()
        if vc.results_post == db.ResultsPost.NOT_STARTED:
            rows = await self.bot.user_db.rated_vcs.get_rated_vc_results(vc_id)
            parts = await self._make_vc_results_parts(vc, channel.guild, rows)
            saved = json.dumps([[embed.to_dict() for embed in part] for part in parts])
            await self.bot.user_db.rated_vcs.start_rated_vc_results_post(
                vc_id, channel.id, saved
            )
        elif vc.results_post == db.ResultsPost.STARTED:
            # Saved with it, by start_rated_vc_results_post.
            assert vc.results_parts is not None
            parts = [
                [discord.Embed.from_dict(embed) for embed in part]
                for part in json.loads(vc.results_parts)
            ]
            try:
                found = await self._posted_result_parts(vc, channel, len(parts))
            except discord.HTTPException as error:
                self._unreadable_results(vc_id, repr(error))
                return
            if found is None:
                self.logger.warning(
                    f'The results of rated virtual contest {vc_id} are given up: '
                    f'more than {_RESULTS_HISTORY_LIMIT} messages came after its '
                    'end, too many to see which parts are there.'
                )
                await self.bot.user_db.rated_vcs.set_rated_vc_results_post(
                    vc_id, db.ResultsPost.DONE
                )
                return
            self._unreadable_vc_channels.discard(vc_id)
            posted = found
        else:
            return
        for number, part in enumerate(parts, start=1):
            if number not in posted:
                await channel.send(embeds=part)
        await self.bot.user_db.rated_vcs.set_rated_vc_results_post(
            vc_id, db.ResultsPost.DONE
        )

    def _unreadable_results(self, vc_id: int, reason: str) -> None:
        """Warn, once, that the results of ``vc_id`` wait for its channel to be
        readable.
        """
        self._rated_vc_errors[vc_id] = reason
        if vc_id in self._unreadable_vc_channels:
            return
        self._unreadable_vc_channels.add(vc_id)
        self.logger.warning(
            f"The results of rated virtual contest {vc_id} aren't posted again "
            "until the bot can read its channel's messages, to see which parts "
            f'are there: {reason}'
        )

    async def _retry_rated_vc_results(self, vc_id: int) -> None:
        """Post the results of the finished rated virtual contest ``vc_id``: in
        the channel where the post started, or if it hasn't, or that channel is
        gone with its messages, in its server's rated virtual contest channel;
        without one, wait.
        """
        vc = await self._stored_vc(vc_id)
        channel = None
        if vc.results_channel_id is not None:
            channel = self.bot.get_channel(vc.results_channel_id)
        if channel is None:
            channel_id = await self.bot.user_db.rated_vcs.get_rated_vc_channel(
                vc.guild_id
            )
            if channel_id is not None:
                channel = self.bot.get_channel(channel_id)
        if channel is None:
            self.logger.info(f'Rated virtual contest {vc_id} has no channel yet.')
            return
        await self._post_rated_vc_results(vc_id, channel)

    async def _find_vc_participations(
        self,
        vc: db.RatedVcRow,
        handles: Sequence[str | None],
        left_at: Sequence[float | None] | None = None,
    ) -> dict[str, virtual.VirtualParticipation]:
        """The participations in the rated virtual contest ``vc`` of the
        members with ``handles``, by handle, who left it when ``left_at`` says
        (None for those who haven't).

        A member's participation is their virtual one, on their own, that
        started from _RATED_VC_EXTRA_TIME before the rated virtual contest
        until it finished, with the submissions made by then: a member who
        started late has a shorter contest. For a member who left, it ends
        when they left. A member without a handle, or whose handle Codeforces
        doesn't know, took no part.
        """
        if left_at is None:
            left_at = [None] * len(handles)
        participations = {}
        for handle, left in zip(handles, left_at, strict=True):
            if handle is None:
                continue
            end = vc.finish_time if left is None else min(vc.finish_time, left)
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
                if submission.creationTimeSeconds <= end
            ]
            participation = virtual.find_participation(
                in_time,
                handle,
                earliest=vc.start_time - _RATED_VC_EXTRA_TIME,
                latest=end,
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
        """Show the standings of the rated virtual contest ``vc_id``, or once it
        has ended and its submissions are judged, finish it: show the final
        standings, save its members' new ratings, then post them.

        If its channel is gone, it waits for it until _RATED_VC_GRACE_TIME after
        the end, then finishes without a post.
        """
        vc = await self._stored_vc(vc_id)
        # Read before the submissions are fetched, so that it never finishes on
        # submissions fetched before its end.
        now = time.time()
        channel_id = await self.bot.user_db.rated_vcs.get_rated_vc_channel(vc.guild_id)
        channel = None if channel_id is None else self.bot.get_channel(channel_id)
        if channel is None and now < vc.finish_time + _RATED_VC_GRACE_TIME:
            # Not in discord.py's cache yet, or gone: the next tick tries again.
            self.logger.info(f'Rated virtual contest {vc_id} has no channel yet.')
            return
        members = await self.bot.user_db.rated_vcs.get_rated_vc_members(vc_id)
        member_ids = [member.user_id for member in members]
        left_at = [member.left_at for member in members]
        handles = [
            await self.bot.user_db.handles.get_handle(member_id, vc.guild_id)
            for member_id in member_ids
        ]
        participations = await self._find_vc_participations(vc, handles, left_at)
        handle_to_member_id = {
            handle: member_id
            for handle, member_id in zip(handles, member_ids, strict=True)
            if handle is not None
        }
        ranklist = await self.bot.cf_cache.ranklist_cache.generate_vc_ranklist(
            vc.contest_id, handle_to_member_id, participations
        )
        handles_shown = list(handle_to_member_id)
        left_handles = frozenset(
            handle.lower()
            for handle, left in zip(handles, left_at, strict=True)
            if handle is not None and left is not None
        )
        # Everyone left after its first standings: it needn't wait for its end.
        everyone_left = bool(members) and all(left is not None for left in left_at)

        judging = any(
            participation.pending for participation in participations.values()
        )
        if channel is None:
            # Gone for good: it finishes all the same once every submission
            # is judged, as its members can't start another meanwhile.
            if not judging:
                await self._finish_rated_vc(
                    vc_id, ranklist, handles, member_ids, post=False
                )
                self.logger.warning(
                    f'Rated virtual contest {vc_id} finished without a post: its '
                    'channel is gone.'
                )
            return
        over = (now >= vc.finish_time or everyone_left) and not judging
        embeds = self._make_vc_standings_embeds(
            vc,
            ranklist,
            handles_shown,
            now=now,
            judging=judging,
            final=over,
            left=left_handles,
        )
        if not over:
            await self._show_vc_standings(vc, channel, embeds)
            return
        try:
            await self._show_vc_standings(vc, channel, embeds)
        except discord.HTTPException as error:
            # Only shown: the ratings and their post matter more.
            self.logger.warning(
                f'The final standings of rated virtual contest {vc_id} were not '
                f'shown. {error!r}'
            )
        await self._finish_rated_vc(
            vc_id,
            ranklist,
            handles,
            member_ids,
            post=True,
            # Everyone left: it ends now, before its time.
            finished_at=now if now < vc.finish_time else None,
        )
        await self._post_rated_vc_results(vc_id, channel)

    async def _finish_rated_vc(
        self,
        vc_id: int,
        ranklist: rl.Ranklist,
        handles: Sequence[str | None],
        member_ids: Sequence[int],
        *,
        post: bool,
        finished_at: float | None = None,
    ) -> None:
        """Finish the rated virtual contest ``vc_id``, in one transaction: save
        the new ratings that its members, with ``handles``, earned in
        ``ranklist``, take out those who took no part, and mark its results to
        post if ``post``; one that ends before its time ends at ``finished_at``.

        Members whose rating an earlier finish saved keep it, as a change
        counts once.
        """
        deltas = {
            member_id: self._get_vc_delta(ranklist, handle)
            for handle, member_id in zip(handles, member_ids, strict=True)
        }
        await self.bot.user_db.rated_vcs.record_rated_vc_results(
            vc_id, deltas, post=post, finished_at=finished_at
        )

    @tasks.task_spec(
        name='WatchRatedVCs',
        waiter=tasks.Waiter.fixed_delay(_WATCHING_RATED_VC_WAIT_TIME),
    )
    async def _watch_rated_vcs_task(self, _: Any) -> None:
        # Both read first: a contest that finishes in this tick, and whose
        # results fail to post, is tried again in the next.
        ongoing = await self.bot.user_db.rated_vcs.get_ongoing_rated_vc_ids()
        unposted = await self.bot.user_db.rated_vcs.get_unposted_rated_vc_ids()
        # Forget the contests that are done.
        kept = set(ongoing) | set(unposted)
        self._rated_vc_errors = {
            vc_id: error
            for vc_id, error in self._rated_vc_errors.items()
            if vc_id in kept
        }
        self._overdue_rated_vcs &= kept
        self._late_results &= kept
        self._unreadable_vc_channels &= kept
        for vc_id in ongoing:
            await self._run_rated_vc_step(vc_id, self._watch_rated_vc)
        for vc_id in unposted:
            await self._run_rated_vc_step(vc_id, self._retry_rated_vc_results)

    async def _run_rated_vc_step(
        self, vc_id: int, step: Callable[[int], Awaitable[None]]
    ) -> None:
        """Run ``step`` for the rated virtual contest ``vc_id``, keeping the
        error that stops it, then warn if the contest is late.

        One contest's failure mustn't hold the others back: Codeforces and
        Discord fail now and then, and the next tick tries again.
        """
        try:
            await step(vc_id)
        except (cf.CodeforcesApiError, discord.HTTPException) as error:
            self._rated_vc_errors[vc_id] = repr(error)
            self.logger.info(f'Rated virtual contest {vc_id} not updated. {error!r}')
        except Exception as error:
            self._rated_vc_errors[vc_id] = repr(error)
            self.logger.warning(
                f'Rated virtual contest {vc_id} not updated. {error!r}',
                exc_info=True,
            )
        else:
            if vc_id not in self._unreadable_vc_channels:
                self._rated_vc_errors.pop(vc_id, None)
        await self._warn_if_overdue(vc_id)

    async def _warn_if_overdue(self, vc_id: int) -> None:
        """Warn, once, if the rated virtual contest ``vc_id`` hasn't finished
        _RATED_VC_GRACE_TIME after its end, or once if its results aren't
        posted by then, naming the error that last stopped it, if one did.
        """
        vc = await self._stored_vc(vc_id)
        if time.time() < vc.finish_time + _RATED_VC_GRACE_TIME:
            return
        if vc.status == db.RatedVC.ONGOING:
            warned, what = self._overdue_rated_vcs, 'has not finished'
        elif vc.results_post in (db.ResultsPost.NOT_STARTED, db.ResultsPost.STARTED):
            warned, what = self._late_results, 'has not posted its results'
        else:
            return
        if vc_id in warned:
            return
        warned.add(vc_id)
        error = self._rated_vc_errors.get(vc_id)
        last = '' if error is None else f'; the last error: {error}'
        self.logger.warning(
            f'Rated virtual contest {vc_id} {what} an hour after its end{last}'
        )

    @hybrid.command(brief='Take a member out of their rated virtual contest')
    @app_commands.describe(
        user='The member to take out of the rated virtual contest they are in'
    )
    async def _unregistervc(self, ctx: GuildContext, user: discord.Member) -> None:
        """Take a member out of the rated virtual contest they are in, if this
        server started it, so that it doesn't change their rating.

        Examples:
            /_unregistervc user:@alice
            ;_unregistervc @alice
        """
        # Only this server's: another server's contest is its own to manage.
        if not await self.bot.user_db.rated_vcs.leave_ongoing_rated_vc(
            user.id, ctx.guild.id
        ):
            raise ContestCogError(
                f"{user.mention} isn't in a rated virtual contest of this server."
            )
        await ctx.send(
            embed=discord_common.embed_success(
                f'Took {user.mention} out of their rated virtual contest.'
            )
        )

    @hybrid.command(brief='Make this channel the rated virtual contest channel')
    async def set_ratedvc_channel(self, ctx: GuildContext) -> None:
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
        await self.bot.user_db.rated_vcs.set_rated_vc_channel(
            ctx.guild.id, ctx.channel.id
        )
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

    @hybrid.command(brief='Show the rated virtual contest channel')
    async def get_ratedvc_channel(self, ctx: GuildContext) -> None:
        """Show the channel where ;ratedvc starts rated virtual contests and
        posts their standings.

        Examples:
            /get_ratedvc_channel
            ;get_ratedvc_channel
        """
        channel_id = await self.bot.user_db.rated_vcs.get_rated_vc_channel(ctx.guild.id)
        channel = None if channel_id is None else ctx.guild.get_channel(channel_id)
        if channel is None:
            raise ContestCogError('There is no rated virtual contest channel.')
        embed = discord_common.embed_success('Rated virtual contest channel')
        embed.add_field(name='Channel', value=channel.mention)
        await ctx.send(embed=embed)

    @hybrid.command(brief="List this server's members by rated virtual contest rating")
    async def vcratings(self, ctx: GuildContext) -> None:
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
            rated = await self.bot.user_db.rated_vcs.get_vc_ratings_for_guild(
                ctx.guild.id
            )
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
    async def vcrating(self, ctx: GuildContext, *members: discord.Member) -> None:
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
            rating_history = await self.bot.user_db.rated_vcs.get_vc_rating_history(
                member.id
            )
            if not rating_history:
                raise ContestCogError(
                    f"{member.mention} hasn't finished a rated virtual contest yet."
                )
            for vc_id, rating in rating_history:
                vc = await self._stored_vc(vc_id)
                date = dt.datetime.fromtimestamp(vc.finish_time)
                plot_data[member.id].append((date, rating))
                min_rating = min(min_rating, rating)
                max_rating = max(max_rating, rating)

        labels: list[Any] = [
            gc.StrWrap(f'{member.display_name} ({plot_data[member.id][-1][1]})')
            for member in members
        ]

        def draw(fig: Figure, ax: Axes) -> None:
            for rating_data in plot_data.values():
                x, y = zip(*rating_data, strict=False)
                ax.plot(
                    x,
                    y,
                    linestyle='-',
                    marker='o',
                    markersize=4,
                    markerfacecolor='white',
                    markeredgewidth=0.5,
                )

            gc.plot_rating_bg(ax, cf.RATED_RANKS)
            fig.autofmt_xdate()

            # plot at least from mid gray to mid purple
            ax.set_ylim(min_rating - 100, max_rating + 200)
            ax.legend(labels, loc='upper left', prop=gc.fontprop)

        embed = discord_common.cf_color_embed(title='Virtual contest ratings')
        await gc.send_plot(ctx, draw, embed)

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
    await bot.add_cog(RatedVc(bot))
