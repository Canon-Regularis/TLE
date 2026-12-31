import contextlib
import datetime as dt
import logging
import time
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

from tle.util import (
    codeforces_common as cf_common,
    contest_format,
    discord_common,
    events,
    hybrid,
    markdown,
    paginator,
    ranklist as rl,
    standings,
)
from tle.util.cache import CacheError, RanklistNotMonitored
from tle.util.context import GuildContext
from tle.util.standings import ContestCogError

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

_CONTESTS_PER_PAGE = 5
_CONTEST_PAGINATE_WAIT_TIME = 5 * 60
_STANDINGS_PAGINATE_WAIT_TIME = 2 * 60
_FINISHED_CONTESTS_LIMIT = 5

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


class Contests(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot

        self.future_contests: list[Any] | None = None
        self.active_contests: list[Any] | None = None
        self.finished_contests: list[Any] | None = None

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

    @events.listener_spec(
        name='ContestListRefreshListener',
        event_cls=events.ContestListRefresh,
        with_lock=True,
    )
    async def _on_contest_list_refresh(self, _: events.ContestListRefresh) -> None:
        self._load_contest_lists()

    def _load_contest_lists(self) -> bool:
        """Read the future, active and finished contests from the contest
        cache; whether there were any. A cache that never loaded leaves the
        lists unknown.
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
        return True

    @staticmethod
    def _make_contest_pages(
        contests: list[Any], title: str
    ) -> list[tuple[str, discord.Embed]]:
        pages = []
        chunks = paginator.chunkify(contests, _CONTESTS_PER_PAGE)
        for chunk in chunks:
            embed = discord_common.cf_color_embed()
            for name, value in contest_format.embed_fields(chunk):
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
            start = contest_format.start_time_format(contest, dt.timezone.utc)
            duration = contest_format.duration_format(contest)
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
        # Each page is a message's text, so it fits 2000 characters.
        pages = standings.standings_pages(contest, ranklist, rows)
        await paginator.paginate(
            channel,
            [(page.content, None) for page in pages],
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
