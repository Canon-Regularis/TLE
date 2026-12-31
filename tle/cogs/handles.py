import asyncio
import builtins
import collections
import contextlib
import dataclasses
import datetime as dt
import html
import io
import logging
import math
import time
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, Literal

import cairo
import discord
import gi
from discord import app_commands
from discord.ext import commands

from tle import constants
from tle.access.rules import Who, satisfies
from tle.util import (
    ansi,
    bot_roles,
    codeforces_api as cf,
    codeforces_common as cf_common,
    db,
    discord_common,
    events,
    handle_linking,
    hybrid,
    markdown,
    oauth,
    paginator,
    table,
    tasks,
)
from tle.util.cache import ContestNotFound
from tle.util.context import NOT_A_MEMBER_TEXT, GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Pango, PangoCairo

_HANDLES_PER_PAGE = 15
_NAME_MAX_LEN = 20
_PAGINATE_WAIT_TIME = 5 * 60  # 5 minutes
_TOP_DELTAS_COUNT = 10
_MAX_RATING_CHANGES_PER_EMBED = 15
# Discord's limit on an embed's description.
_EMBED_DESCRIPTION_MAX = 4096
_UPDATE_HANDLE_STATUS_INTERVAL = 6 * 60 * 60  # 6 hours
# How often rank updates are caught up on, and how long after its rating
# changes a contest is still caught up on: the changes of one rated while the
# bot was down, or before it was ready, were sent when nobody listened.
_CATCH_UP_INTERVAL = 10 * 60
_CATCH_UP_WINDOW = 48 * 60 * 60
# How long a rank update waits for a server's member list to load, from when
# this run of the bot first finds it loading. discord.py's count of a
# server's members can stay wrong, so after this the update goes ahead with
# the members known.
_MEMBER_LIST_GRACE = 30 * 60

# What the options that take a choice accept, by command and option, for a
# value that is missing or isn't one of them. discord.py's own reply names the
# option instead, such as arg.
_CHOICES = {
    ('roleupdate auto', 'arg'): 'Choose `on` or `off`.',
    ('roleupdate channel', 'arg'): 'Choose `here` or `off`.',
    ('roleupdate publish', 'arg'): 'Choose a contest ID, such as `1950`.',
    ('role', 'action'): 'Choose `give` to take the role, or `remove` to drop it.',
    ('role', 'which'): 'Choose `duel` or `vc`.',
}
# The roles that /role hands out, by the choice that names them. Replies say
# what each is for, never its name.
_PING_ROLES = {'duel': bot_roles.DUEL, 'vc': bot_roles.VC}
# The trusted role, as replies name it: by what it is, never by its name or id.
_NO_TRUSTED_ROLE = 'This server has no trusted role, so nobody can be made trusted.'
_SHARED_TRUSTED_ROLE = (
    "Several roles here have the trusted role's name, so I give none. Ask a "
    'member with Manage Server to choose it with `/access staff-role`.'
)
# Why the trusted role can't be given, when Discord refuses it.
_TRUSTED_ROLE_REFUSED = (
    "I can't give the trusted role: it must be below my highest role, and I "
    'need the Manage Roles permission.'
)
# Why it can't be taken away, likewise.
_TRUSTED_ROLE_NOT_TAKEN = (
    "I can't take the trusted role: it must be below my highest role, and I "
    'need the Manage Roles permission.'
)
# The most members someone who isn't a moderator or admin may make trusted
# with ;handle refer in 24 hours (db.REFERRAL_WINDOW), in each server.
_REFERRALS_PER_DAY = 3
# How often a member can use ;handle unmagic, in seconds.
UNMAGIC_COOLDOWN_SECONDS = 60
# How many referred members a page of ;handle referrals lists.
_REFERRALS_PER_PAGE = 15


class HandleCogError(commands.CommandError):
    pass


def rating_to_color(rating: int | str | None) -> tuple[int, int, int]:
    """returns (r, g, b) pixels values corresponding to rating"""
    # TODO: Integrate these colors with the ranks in codeforces_api.py
    BLACK = (10, 10, 10)
    RED = (255, 20, 20)
    BLUE = (0, 0, 200)
    GREEN = (0, 140, 0)
    ORANGE = (250, 140, 30)
    PURPLE = (160, 0, 120)
    CYAN = (0, 165, 170)
    GREY = (70, 70, 70)
    if rating is None or rating == 'N/A':
        return BLACK
    rating = int(rating)
    if rating < 1200:
        return GREY
    if rating < 1400:
        return GREEN
    if rating < 1600:
        return CYAN
    if rating < 1900:
        return BLUE
    if rating < 2100:
        return PURPLE
    if rating < 2400:
        return ORANGE
    return RED


FONTS = [
    'Noto Sans',
    'Noto Sans CJK JP',
    'Noto Sans CJK SC',
    'Noto Sans CJK TC',
    'Noto Sans CJK HK',
    'Noto Sans CJK KR',
]


def get_gudgitters_image(
    rankings: list[tuple[int, str, str, int | None, int]],
) -> discord.File:
    """return PIL image for rankings"""
    SMOKE_WHITE = (250, 250, 250)
    BLACK = (0, 0, 0)

    DISCORD_GRAY = (0.212, 0.244, 0.247)

    ROW_COLORS = ((0.95, 0.95, 0.95), (0.9, 0.9, 0.9))

    WIDTH = 900
    HEIGHT = 450
    BORDER_MARGIN = 20
    COLUMN_MARGIN = 10
    HEADER_SPACING = 1.25
    WIDTH_RANK = 0.08 * WIDTH
    WIDTH_NAME = 0.38 * WIDTH
    LINE_HEIGHT = (HEIGHT - 2 * BORDER_MARGIN) / (10 + HEADER_SPACING)

    # Cairo+Pango setup
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, WIDTH, HEIGHT)
    context = cairo.Context(surface)
    context.set_line_width(1)
    context.set_source_rgb(*DISCORD_GRAY)
    context.rectangle(0, 0, WIDTH, HEIGHT)
    context.fill()
    layout = PangoCairo.create_layout(context)
    layout.set_font_description(
        Pango.font_description_from_string(','.join(FONTS) + ' 20')
    )
    layout.set_ellipsize(Pango.EllipsizeMode.END)

    def draw_bg(y: float, color_index: int) -> None:
        nxty = y + LINE_HEIGHT

        # Simple
        context.move_to(BORDER_MARGIN, y)
        context.line_to(WIDTH, y)
        context.line_to(WIDTH, nxty)
        context.line_to(0, nxty)
        context.set_source_rgb(*ROW_COLORS[color_index])
        context.fill()

    def draw_row(
        pos: str,
        username: str,
        handle: str,
        rating: str,
        color: tuple[int, int, int],
        y: float,
        bold: bool = False,
    ) -> None:
        context.set_source_rgb(*[x / 255.0 for x in color])

        context.move_to(BORDER_MARGIN, y)

        def draw(text: str, width: float = -1) -> None:
            text = html.escape(text)
            if bold:
                text = f'<b>{text}</b>'
            layout.set_width((width - COLUMN_MARGIN) * 1000)  # pixel = 1000 pango units
            layout.set_markup(text, -1)
            PangoCairo.show_layout(context, layout)
            context.rel_move_to(width, 0)

        draw(pos, WIDTH_RANK)
        draw(username, WIDTH_NAME)
        draw(handle, WIDTH_NAME)
        draw(rating)

    #

    y: float = BORDER_MARGIN

    # draw header
    draw_row('#', 'Name', 'Handle', 'Points', SMOKE_WHITE, y, bold=True)
    y += LINE_HEIGHT * HEADER_SPACING

    for i, (pos, name, handle, rating, score) in enumerate(rankings):
        color = rating_to_color(rating)
        draw_bg(y, i % 2)
        draw_row(
            str(pos),
            f'{name} ({rating if rating else "N/A"})',
            handle,
            str(score),
            color,
            y,
        )
        if rating and rating >= 3000:  # nutella
            draw_row('', name[0], handle[0], '', BLACK, y)
        y += LINE_HEIGHT

    image_data = io.BytesIO()
    surface.write_to_png(image_data)
    image_data.seek(0)
    discord_file = discord.File(image_data, filename='gudgitters.png')
    return discord_file


def _make_profile_embed(
    member: discord.Member, user: cf.User, *, mode: str
) -> discord.Embed:
    assert mode in ('set', 'get')
    if mode == 'set':
        desc = (
            f'Handle for {member.mention} successfully set to'
            f' **{markdown.link(user.handle, user.url)}**'
        )
    else:
        desc = (
            f'Handle for {member.mention} is currently set to'
            f' **{markdown.link(user.handle, user.url)}**'
        )
    if user.rating is None:
        embed = discord.Embed(description=desc)
        embed.add_field(name='Rating', value='Unrated', inline=True)
    else:
        embed = discord.Embed(description=desc, color=user.rank.color_embed)
        embed.add_field(name='Rating', value=user.rating, inline=True)
        embed.add_field(name='Rank', value=user.rank.title, inline=True)
    embed.set_thumbnail(url=f'{user.titlePhoto}')
    return embed


# The most characters of countries that handle list names in its title, which
# each page's message repeats: Discord takes 2000 at most.
_COUNTRIES_TEXT_LIMIT = 1000


def _countries_text(countries: list[str]) -> str:
    """``countries``, each once, as handle list's title names them, cut with
    an ellipsis to ``_COUNTRIES_TEXT_LIMIT``.
    """
    shown: list[str] = []
    for country in dict.fromkeys(countries):
        text = markdown.code(country)
        if len(', '.join([*shown, text, '…'])) > _COUNTRIES_TEXT_LIMIT:
            shown.append('…')
            break
        shown.append(text)
    return ', '.join(shown)


def _make_pages(
    users: list[tuple[discord.Member, str, int | None]], title: str
) -> list[tuple[str, discord.Embed]]:
    chunks = paginator.chunkify(users, _HANDLES_PER_PAGE)
    pages = []
    done = 0

    style = table.Style('{:>}  {:<}  {:<}  {:<}')
    for chunk in chunks:
        t = table.Table(style)
        t += table.Header('#', 'Name', 'Handle', 'Rating')
        t += table.Line()
        for i, (member, handle, rating) in enumerate(chunk):
            name = member.display_name
            if len(name) > _NAME_MAX_LEN:
                name = name[: _NAME_MAX_LEN - 1] + '…'
            rank = cf.rating2rank(rating)
            rating_str = 'N/A' if rating is None else str(rating)
            colors = ansi.make_cell_colors(rank, ncols=4, handle_col=2)
            t += table.Data(
                i + done,
                name,
                handle,
                f'{rating_str} ({rank.title_abbr})',
                colors=colors,
            )
        table_str = markdown.code_block(str(t), 'ansi')
        embed = discord_common.cf_color_embed(description=table_str)
        pages.append((title, embed))
        done += len(chunk)
    return pages


@dataclasses.dataclass(frozen=True)
class _Reason:
    """Why a member's rank role wasn't updated: ``text`` for the log,
    ``kind`` for /roleupdate now's reply, and the rank without a role.
    """

    text: str
    kind: Literal['handle', 'rank_role', 'shared', 'unsuitable', 'refused', 'discord']
    rank: str | None = None


@dataclasses.dataclass
class RankRoleReport:
    """What one server's rank role update did: how many members it updated,
    and how many it didn't, by reason.
    """

    updated: int = 0
    not_updated: collections.Counter[_Reason] = dataclasses.field(
        default_factory=collections.Counter
    )

    @property
    def failed(self) -> int:
        return sum(self.not_updated.values())

    @property
    def total(self) -> int:
        return self.updated + self.failed

    def summary(self) -> str:
        """The reasons, the most common first, each with its count."""
        return ', '.join(
            f'{reason.text} for {count}'
            for reason, count in self.not_updated.most_common()
        )


def _rank_role_problem(
    guild: discord.Guild,
    roles: dict[str, discord.Role | bot_roles.RoleChoiceError],
    rank: cf.Rank,
) -> _Reason | None:
    """Why no member of ``guild`` can get the role for ``rank`` now, or None."""
    if rank == cf.UNRATED_RANK:
        return None
    title = rank.title
    role = roles[title]
    if isinstance(role, bot_roles.RoleChoiceError):
        if role.kind == 'missing':
            return _Reason(f'no role for rank {title}', 'rank_role', title)
        if role.kind == 'taken' and role.other is not None:
            return _Reason(
                f'the role named {title} is the role for {role.other.label}',
                'shared',
                title,
            )
        return _Reason(
            f'{role.count} roles are named after rank {title}', 'shared', title
        )
    problem = discord_common.chosen_role_problem(role, guild.me)
    if problem is not None:
        return _Reason(
            f"the role for rank {title} can't be given: {problem.text}",
            'unsuitable',
            title,
        )
    return None


def _members(count: int) -> str:
    return f'{count} member' if count == 1 else f'{count} members'


def _member_list_problem(guild: discord.Guild) -> str | None:
    """Why ``guild``'s member list can't be trusted now to say who left, or
    None. discord.py counts a server as chunked once it has all its members.
    """
    if guild.unavailable:
        return 'the server is unavailable'
    if not guild.chunked:
        return "its member list hasn't fully loaded"
    return None


def _status_text(change: db.StatusChange) -> str:
    """/_updatestatus's reply: what it changed."""
    again = f' ({change.activated} of them again)' if change.activated else ''
    return (
        f'Marked {_members(change.active)} with a linked handle as active{again}, '
        f'and {change.deactivated} who left as inactive.'
    )


def _not_updated_text(report: RankRoleReport) -> str:
    """/roleupdate now's reply when some rank roles weren't updated: how many
    for each reason, and what to do about it.
    """
    by_kind: collections.Counter[str] = collections.Counter()
    ranks = set()
    for reason, count in report.not_updated.items():
        by_kind[reason.kind] += count
        if reason.rank is not None and reason.kind == 'rank_role':
            ranks.add(reason.rank)
    lines = [
        f'Updated the rank role of {report.updated} of {_members(report.total)}'
        ' with a linked handle. Not updated:'
    ]
    if by_kind['rank_role']:
        missing = ', '.join(markdown.code(rank) for rank in sorted(ranks))
        lines.append(
            f'- {_members(by_kind["rank_role"])} whose rank has no role here: '
            f'{missing}. Add a role named after each rank, then try again.'
        )
    for kind, what in (
        ('shared', 'whose rank role has a name several roles share'),
        ('unsuitable', "whose rank role I can't give"),
    ):
        if by_kind[kind]:
            named = ', '.join(
                markdown.code(reason.rank)
                for reason in report.not_updated
                if reason.kind == kind and reason.rank is not None
            )
            lines.append(
                f'- {_members(by_kind[kind])} {what}: {named}. See `/access show`, '
                'and choose a role with `/access role`.'
            )
    if by_kind['refused']:
        lines.append(
            f'- {_members(by_kind["refused"])} that Discord refused: my highest '
            'role must be above the rank roles, and I need the Manage Roles '
            'permission.'
        )
    if by_kind['discord']:
        lines.append(
            f'- {_members(by_kind["discord"])} as Discord failed. Try again later.'
        )
    if by_kind['handle']:
        lines.append(
            f'- {_members(by_kind["handle"])} whose handle Codeforces no longer has.'
        )
    return '\n'.join(lines)


@dataclasses.dataclass
class _Renames:
    """What ;handle unmagic did, one line for each handle: renamed, skipped
    and failed.
    """

    changed: list[str] = dataclasses.field(default_factory=list)
    skipped: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)

    def embed(self) -> discord.Embed:
        """The reply: the counts, then each handle under its heading, cut to
        fit an embed. Those that need a look come first, so that a cut drops
        only handles that changed.
        """
        if not (self.changed or self.skipped or self.failed):
            return discord_common.embed_success(
                'No linked handle has changed on Codeforces.'
            )
        lines = [
            f'Changed {len(self.changed)}, skipped {len(self.skipped)}, failed '
            f'{len(self.failed)}.'
        ]
        for title, each in (
            ('Failed', self.failed),
            ('Skipped', self.skipped),
            ('Changed', self.changed),
        ):
            if each:
                lines += ['', f'**{title}**', *each]
        text = _fit(lines, _EMBED_DESCRIPTION_MAX)
        if self.skipped or self.failed:
            return discord_common.embed_alert(text)
        return discord_common.embed_success(text)


def _fit(lines: list[str], limit: int) -> str:
    """``lines``, one per line, as many as fit in ``limit`` characters; if
    some don't, a last line says how many handles were left out.
    """
    kept = list(lines)
    text = '\n'.join(kept)
    while len(text) > limit:
        kept.pop()
        # No heading, nor the blank line before it, left with nothing under it.
        while kept and (not kept[-1] or kept[-1].startswith('**')):
            kept.pop()
        left_out = sum(
            1 for line in lines[len(kept) :] if line and not line.startswith('**')
        )
        text = '\n'.join([*kept, f'…and {left_out} more'])
    return text


def _linked_handle_line(platform: str, handle: str, url: str) -> str:
    """'**Platform:** handle', the handle linked to its profile."""
    return f'**{platform}:** {markdown.link(handle, url)}'


class Handles(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot
        self.logger: logging.Logger = logging.getLogger(self.__class__.__name__)
        self.converter: commands.MemberConverter = commands.MemberConverter()
        # Where rating changes come from, once loaded; none without TLE's
        # caches, as in tests.
        self._event_sys: events.EventSystem | None = None
        # When each server was first found with its member list loading.
        self._loading_since: dict[int, float] = {}

    async def cog_load(self) -> None:
        # The caches start before the cogs load, and may send rating changes
        # before the bot is ready: the listener leaves those to the catch-up.
        self._event_sys = getattr(self.bot, 'event_sys', None)
        if self._event_sys is not None:
            self._event_sys.add_listener(self._on_rating_changes)

    async def cog_unload(self) -> None:
        if self._event_sys is not None:
            with contextlib.suppress(events.ListenerNotRegistered):
                self._event_sys.remove_listener(self._on_rating_changes)
            self._event_sys = None
        for task in (self._set_ex_users_inactive_task, self._catch_up_task):
            assert isinstance(task, tasks.Task)
            await task.stop()

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # Once, though the bot is ready again after each reconnect.
        for task in (self._set_ex_users_inactive_task, self._catch_up_task):
            assert isinstance(task, tasks.Task)
            if not task.running:
                task.start()

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self.bot.user_db.handles.set_inactive([(member.guild.id, member.id)])

    @hybrid.command(brief="Mark this server's current members as active")
    @app_commands.describe(
        force='Mark them even if more than half the linked handles here would go '
        'inactive; no if left out'
    )
    async def _updatestatus(self, ctx: GuildContext, force: bool = False) -> None:
        """Mark the linked handles of this server's current members as active,
        and those of members who have left as inactive.

        Rank updates and ;handle list leave out inactive handles. The bot keeps
        this up to date as members join and leave, so you need this only if it
        missed some, for example while it was offline.

        It waits until the server's member list has fully loaded. If at least
        10 handles, and more than half of the active ones, would go inactive at
        once, it refuses unless you add force.

        Examples:
            /_updatestatus
            ;_updatestatus
            /_updatestatus force:true
        """
        problem = _member_list_problem(ctx.guild)
        if problem is not None:
            raise HandleCogError(
                f"I can't update the handles' status now: {problem}. Try again in "
                'a few minutes.'
            )
        try:
            change = await self.bot.user_db.handles.mark_active_members(
                ctx.guild.id, [m.id for m in ctx.guild.members], force=force
            )
        except db.TooManyInactiveError as e:
            raise HandleCogError(
                f'{e.count} of the {e.active} linked handles here would be marked '
                'inactive. If those members really left, use '
                '`/_updatestatus force:true`.'
            ) from e
        await ctx.send(_status_text(change))

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        rc = await self.bot.user_db.handles.update_status(member.guild.id, [member.id])
        if rc != 1:
            return  # no handle linked here
        # The status above is kept up to date anyway; the rank role is not
        # given where ALLOWED_GUILD_IDS leaves the server out.
        if not discord_common.bot_works_in(self.bot, member.guild.id):
            return
        # A server that turned automatic updates off manages rank roles itself.
        if not await self.bot.user_db.rank_updates.has_auto_role_update_enabled(
            member.guild.id
        ):
            return
        handle = await self.bot.user_db.handles.get_handle(member.id, member.guild.id)
        if handle is None:  # unlinked since
            return
        try:
            report = await self._update_ranks(member.guild, [(member.id, handle)])
        except cf.CodeforcesApiError as e:
            # Such as Codeforces being down: no bug, so not left to
            # discord.py's handler, which would log it as an error with its
            # traceback. The client warns about what matters: an outage that
            # lasts, or a refusal it doesn't expect.
            self.logger.info(
                f'Rank role of member {member.id}, who joined server'
                f' {member.guild.id}, not updated: {e!r}'
            )
            return
        self._warn_not_updated(member.guild, report)

    @tasks.task_spec(
        name='SetExUsersInactive',
        waiter=tasks.Waiter.fixed_delay(_UPDATE_HANDLE_STATUS_INTERVAL),
    )
    async def _set_ex_users_inactive_task(self, _: Any) -> None:
        # Members who left, or came back, while the bot was offline. Each
        # server on its own: one that can't be trusted now is left for later.
        for guild in builtins.list(self.bot.guilds):
            where = f'server {guild.name} ({guild.id})'
            problem = _member_list_problem(guild)
            if problem is not None:
                self.logger.info(f'Handle status of {where} not updated: {problem}.')
                continue
            try:
                change = await self.bot.user_db.handles.mark_active_members(
                    guild.id, [member.id for member in guild.members]
                )
            except db.DatabaseDisabledError:
                return
            except db.TooManyInactiveError as e:
                self.logger.warning(
                    f'Handle status of {where} not updated: {e.count} of its '
                    f'{e.active} active handles would be marked inactive at once. '
                    'If those members really left, use /_updatestatus force:true '
                    'there.'
                )
                continue
            except Exception:
                self.logger.exception(f'Handle status of {where} not updated')
                continue
            if change.activated or change.deactivated:
                self.logger.info(
                    f'Handle status of {where}: {change.activated} marked active '
                    f'again, {change.deactivated} marked inactive.'
                )

    @events.listener_spec(
        name='RatingChangesListener',
        event_cls=events.RatingChangesUpdate,
        with_lock=True,
    )
    async def _on_rating_changes(self, event: events.RatingChangesUpdate) -> None:
        if not self.bot.is_ready():
            # The servers aren't known yet. The catch-up runs once they are.
            self.logger.info(
                f'Rank update for contest {event.contest.id} left to the catch-up: '
                'the bot is not ready yet.'
            )
            return
        await self._handle_contest(event.contest, event.rating_changes, time.time())

    def _served_guilds(self) -> builtins.list[discord.Guild]:
        """The servers the bot is in that have rank updates: those that
        ALLOWED_GUILD_IDS lists, or all if it lists none. The others are never
        claimed, so are left out of the catch-up's count too.
        """
        return [
            guild
            for guild in self.bot.guilds
            if discord_common.bot_works_in(self.bot, guild.id)
        ]

    async def _handle_contest(
        self,
        contest: cf.Contest,
        changes: builtins.list[cf.RatingChange],
        now: float,
    ) -> None:
        """The rank update after ``contest``, rated with ``changes``, in each
        server that has not had it, at ``now``, but not those ALLOWED_GUILD_IDS
        leaves out (``_served_guilds``); see _handle_server.
        """
        change_by_handle = {change.handle: change for change in changes}
        rated_at = max(
            (change.ratingUpdateTimeSeconds for change in changes), default=None
        )
        guilds = self._served_guilds()
        # Each server logs its own failures, which stop nothing else.
        handled = await asyncio.gather(
            *(
                self._handle_server(guild, contest, change_by_handle, rated_at, now)
                for guild in guilds
            )
        )
        self.logger.info(
            f'Rank update for contest {contest.id} finished in {sum(handled)} servers.'
        )

    async def _handle_server(
        self,
        guild: discord.Guild,
        contest: cf.Contest,
        change_by_handle: dict[str, cf.RatingChange],
        rated_at: int | None,
        now: float,
    ) -> bool:
        """The rank update of ``guild`` after ``contest``, once: it is claimed
        first, so that neither a restart nor the catch-up does it again, and
        one cut short is never done twice. A server the bot joined after the
        rating changes is passed over. One whose members aren't all known now
        is left unclaimed, to the catch-up: while it is unavailable, or for
        30 minutes from when this run first found its member list loading;
        after that, the update goes ahead with the members known, and a
        warning says so. Whether it was done; a failure is logged.
        """
        where = f'server {guild.name} ({guild.id})'
        problem = _member_list_problem(guild)
        if problem is not None:
            # An unavailable server waits until it is back, whatever it was
            # noted as before.
            since = None if guild.unavailable else self._loading_since.get(guild.id)
            if since is None or now - since < _MEMBER_LIST_GRACE:
                self.logger.info(
                    f'Rank update of {where} after contest {contest.id} left to '
                    f'the catch-up: {problem}.'
                )
                return False
        try:
            joined = guild.me.joined_at if guild.me is not None else None
            late = (
                joined is not None
                and rated_at is not None
                and joined.timestamp() > rated_at
            )
            if not await self.bot.user_db.rank_updates.claim_rank_update(
                guild.id, contest.id
            ):
                return False  # done already
            if late:
                return False  # the bot wasn't there then
            if problem is not None:
                self.logger.warning(
                    f'Rank update of {where} after contest {contest.id} done with '
                    f'the members known, as {problem} after 30 minutes.'
                )
            await self._after_contest(guild, contest, change_by_handle)
        except db.DatabaseDisabledError:
            return False  # --nodb: nothing is recorded, nor done
        except Exception:
            self.logger.exception(
                f'Rank update of server {guild.name} ({guild.id}) after contest '
                f'{contest.id} failed'
            )
            return False
        return True

    @tasks.task_spec(
        name='RankUpdateCatchUp',
        waiter=tasks.Waiter.fixed_delay(_CATCH_UP_INTERVAL),
    )
    async def _catch_up_task(self, _: Any) -> None:
        await self._catch_up(time.time())

    def _note_member_lists(self, now: float) -> None:
        """Note, as of ``now``, which servers' member lists are loading, and
        since when in this run of the bot; see _handle_server. A server that is
        unavailable is not loading yet: its list loads once it is back. Each
        catch-up notes them, contest or not, so that a list found loading again
        later starts afresh; until noted, a server whose list is loading waits.
        """
        loading = set()
        for guild in self.bot.guilds:
            if not guild.unavailable and _member_list_problem(guild) is not None:
                loading.add(guild.id)
                self._loading_since.setdefault(guild.id, now)
        for guild_id in builtins.list(self._loading_since):
            if guild_id not in loading:
                del self._loading_since[guild_id]

    async def _catch_up(self, now: float) -> None:
        """Do the rank updates that were missed: those of contests rated in
        the last 48 hours, since rank updates were first recorded, in each
        server that has not had them. Their rating changes were sent while
        the bot was down or not ready, and are never sent again.
        """
        self._note_member_lists(now)
        cf_cache = getattr(self.bot, 'cf_cache', None)
        if cf_cache is None:
            return
        try:
            start = await self.bot.user_db.rank_updates.rank_update_start()
        except db.DatabaseDisabledError:
            return  # --nodb: no rank update is recorded
        since = max(start, now - _CATCH_UP_WINDOW)
        finished = cf_cache.contest_cache.get_contests_in_phase('FINISHED')
        for contest in builtins.list(finished):
            # TLE looks for a contest's rating changes for 36 hours after it
            # ends: one that ended long before can't have been rated since.
            if contest.end_time is None or contest.end_time < since - _CATCH_UP_WINDOW:
                continue
            try:
                # Done in every server it is done in: its changes needn't be
                # read again.
                claimed = await self.bot.user_db.rank_updates.rank_update_claims(
                    contest.id
                )
                if all(guild.id in claimed for guild in self._served_guilds()):
                    continue
                changes = (
                    await cf_cache.rating_changes_cache.get_rating_changes_for_contest(
                        contest.id
                    )
                )
                if not changes:
                    continue
                if max(change.ratingUpdateTimeSeconds for change in changes) < since:
                    continue
                self.logger.info(
                    f'Catching up on the rank update after contest {contest.id}.'
                )
                await self._handle_contest(contest, changes, now)
            except Exception:
                self.logger.exception(
                    f'Rank update after contest {contest.id} not caught up on'
                )

    async def _after_contest(
        self,
        guild: discord.Guild,
        contest: cf.Contest,
        change_by_handle: dict[str, cf.RatingChange],
    ) -> None:
        """Update the rank roles of ``guild`` after ``contest``, if it updates
        them automatically, then post its rank changes, if it has a channel
        for them. Each step's failure is logged, and stops neither the other
        step nor another server.
        """
        where = f'server {guild.name} ({guild.id})'
        auto = False
        try:
            auto = await self.bot.user_db.rank_updates.has_auto_role_update_enabled(
                guild.id
            )
            if auto:
                # It saves renamed handles too, before the post matches them.
                report = await self._update_ranks_all(guild)
                self._warn_not_updated(guild, report)
        except cf.CodeforcesApiError as e:
            # Such as Codeforces being down: no bug. The client warns about
            # what matters: an outage that lasts.
            self.logger.info(
                f'Rank roles of {where} not updated after contest {contest.id}: {e!r}'
            )
        except Exception:
            self.logger.exception(
                f'Rank roles of {where} not updated after contest {contest.id}'
            )
        if not auto:
            await self._save_renames_before_post(
                guild, contest.id, change_by_handle, only_if_posted=True
            )
        try:
            await self._post_rank_changes(guild, contest, change_by_handle)
        except Exception:
            self.logger.exception(
                f'Rank changes of contest {contest.id} not posted in {where}'
            )

    async def _save_renames_before_post(
        self,
        guild: discord.Guild,
        contest_id: int,
        change_by_handle: dict[str, cf.RatingChange],
        *,
        only_if_posted: bool,
    ) -> None:
        """Save the renamed handles of ``guild``'s members, so that a post of
        the rank changes of contest ``contest_id`` matches them; with
        ``only_if_posted``, only if ``guild`` posts them. See _refresh_renames.

        A failure is logged, and the post goes on with the handles stored.
        """
        where = f'server {guild.name} ({guild.id})'
        try:
            if (
                only_if_posted
                and await self.bot.user_db.rank_updates.get_rankup_channel(guild.id)
                is None
            ):
                return
            await self._refresh_renames(guild, {h.lower() for h in change_by_handle})
        except cf.CodeforcesApiError as e:
            self.logger.info(
                f'Renamed handles of {where} not looked up for contest '
                f'{contest_id}: {e!r}'
            )
        except Exception:
            self.logger.exception(
                f'Renamed handles of {where} not looked up for contest {contest_id}'
            )

    async def _refresh_renames(
        self, guild: discord.Guild, matched: Collection[str] = ()
    ) -> None:
        """Save the new handle of each member of ``guild`` whose account
        Codeforces now answers under another one; see _save_renames. Handles
        in ``matched``, in lower case, are found already, and not looked up.
        """
        member_by_handle: dict[str, discord.Member] = {}
        for user_id, handle in await self.bot.user_db.handles.get_handles_for_guild(
            guild.id
        ):
            member = guild.get_member(user_id)
            if member is not None and handle.lower() not in matched:
                member_by_handle[handle] = member
        if not member_by_handle:
            return
        users = await cf.resolve_redirects(
            builtins.list(member_by_handle), skip_filter=True
        )
        await self.bot.user_db.handles.cache_cf_users(builtins.list(users.values()))
        await self._save_renames(guild, member_by_handle, users)

    async def _post_rank_changes(
        self,
        guild: discord.Guild,
        contest: cf.Contest,
        change_by_handle: dict[str, cf.RatingChange],
    ) -> None:
        """Post the rank changes of ``guild``'s members in ``contest`` in its
        channel for them, if it has one and somebody there was rated.
        """
        channel_id = await self.bot.user_db.rank_updates.get_rankup_channel(guild.id)
        if channel_id is None:
            return
        where = f'server {guild.name} ({guild.id})'
        channel = guild.get_channel(channel_id)
        if channel is None:
            self.logger.warning(
                f'Rank changes of contest {contest.id} not posted in {where}: its '
                f'channel {channel_id} is gone.'
            )
            return
        try:
            embeds = await self._make_rankup_embeds(guild, contest, change_by_handle)
        except HandleCogError:
            return  # nobody here was rated
        if not isinstance(channel, discord.abc.Messageable):
            self.logger.warning(
                f'Rank changes of contest {contest.id} not posted in {where}: its '
                f"channel {channel_id} doesn't take messages."
            )
            return
        try:
            for batch in discord_common.embed_batches(embeds):
                await channel.send(embeds=batch)
        except discord.HTTPException as e:
            self.logger.warning(
                f'Rank changes of contest {contest.id} not posted in {where}: {e!r}'
            )

    def _warn_not_updated(self, guild: discord.Guild, report: RankRoleReport) -> None:
        """Sum up, in one warning, the members of ``guild`` whose rank role an
        automatic update couldn't update; each has its own line at INFO.
        """
        if not report.failed:
            return
        roles = 'rank role' if report.failed == 1 else 'rank roles'
        self.logger.warning(
            f'Server {guild.name} ({guild.id}): {report.failed} {roles} not '
            f'updated: {report.summary()}.'
        )

    @hybrid.group(brief='Link, show and look up Codeforces handles')
    async def handle(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show the handles a member has linked: yours, if you name no one.

        The commands in this group link Codeforces handles, look them up, and
        keep them up to date when members change them.

        Examples:
            ;handle
            ;handle @alice
        """
        await self._show_handles(ctx, member)

    # /handle show and ;handle show are one hybrid subcommand, which Discord's
    # picker describes with its own brief. A group fallback would get the
    # group's brief instead, and couldn't sit beside a prefix-only show: as
    # discord.py makes the cog, it re-adds each subcommand to its group, first
    # removing the slash command of that name, which would drop the fallback.
    @handle.command(name='show', brief="Show a member's linked handles")
    @app_commands.describe(member='Whose handles to show; yours if left out')
    async def show(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show the handles a member has linked: yours, if you name no one.

        That is their Codeforces handle, and the accounts they linked with
        /link, such as AtCoder.

        Examples:
            /handle show
            /handle show member:@alice
            ;handle show @alice
        """
        await self._show_handles(ctx, member)

    async def _show_handles(
        self, ctx: GuildContext, member: discord.Member | None
    ) -> None:
        # The access check refuses DMs first; kept for a direct call.
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        # Your own, also as a User just after leaving: nothing here needs a
        # Member.
        shown = ctx.author if member is None else member
        lines = []
        handle = await self.bot.user_db.handles.get_handle(shown.id, ctx.guild.id)
        if handle:
            url = f'{cf.PROFILE_BASE_URL}{handle}'
            lines.append(_linked_handle_line('Codeforces', handle, url))
        lines += await self._kcpc_handle_lines(ctx.guild.id, shown)
        if not lines:
            raise HandleCogError(f'{shown.mention} has not linked any handles.')
        embed = discord_common.embed_neutral('\n'.join(lines))
        embed.title = f'Handles of {markdown.escape(shown.display_name)}'
        await ctx.send(embed=embed)

    async def _kcpc_handle_lines(
        self, guild_id: int, member: discord.Member | discord.User
    ) -> list[str]:
        """The accounts the member linked with KCPC's /link, if KCPC is running."""
        kcpc = getattr(self.bot, 'kcpc', None)
        if kcpc is None:
            return []
        try:
            # Imported here, as KCPC is optional: a KCPC module that fails to
            # import must not stop this cog from loading.
            from tle.kcpc.features.accounts import directory

            accounts = await directory.linked_accounts(kcpc, guild_id, member.id)
            return [
                _linked_handle_line(
                    directory.platform_name(platform),
                    linked,
                    directory.profile_url(platform, linked),
                )
                for platform, linked in accounts
            ]
        except Exception:
            # The member's Codeforces handle is still worth showing.
            self.logger.exception(f'Could not list the KCPC accounts of {member}')
            return []

    async def maybe_add_trusted_role(self, member: discord.Member) -> None:
        """Add trusted role for eligible users.

        See `handle_linking.maybe_add_trusted_role`.
        """
        await handle_linking.maybe_add_trusted_role(
            member, user_db=self.bot.user_db, log=self.logger
        )

    async def update_member_rank_role(
        self,
        member: discord.Member,
        rank: cf.Rank,
        *,
        reason: str,
        roles: dict[str, discord.Role | bot_roles.RoleChoiceError] | None = None,
    ) -> None:
        """Give `member` the role for `rank` in place of any other rank role.

        See `handle_linking.update_member_rank_role`.
        """
        await handle_linking.update_member_rank_role(
            member,
            rank,
            reason=reason,
            user_db=self.bot.user_db,
            log=self.logger,
            roles=roles,
        )

    @handle.command(brief='Link a member to a Codeforces handle', aliases=['link'])
    @app_commands.describe(
        member='The member to link', handle='Their Codeforces handle, such as tourist'
    )
    async def set(self, ctx: GuildContext, member: discord.Member, handle: str) -> None:
        """Link a member to a Codeforces handle, in place of any they had.

        They get the role for the handle's Codeforces rank instead of their
        old rank role.

        Examples:
            ;handle set @alice tourist
        """
        async with ctx.typing():
            # CF API returns correct handle ignoring case, update to it
            (user,) = await cf.user.info(handles=[handle])
            result = await self._set(ctx, member, user)
        embeds = [_make_profile_embed(member, user, mode='set')]
        if result.role_problem is not None:
            embeds.append(
                discord_common.embed_alert(
                    f"{member.mention} is linked, but I couldn't give them their "
                    f'rank role: {result.role_problem}. Fix it, then use '
                    '`/roleupdate now`.'
                )
            )
        await ctx.send(embeds=embeds)

    async def _set_from_oauth(
        self, guild: discord.Guild, member: discord.Member, user: cf.User
    ) -> handle_linking.LinkResult:
        """Link `member` to `user`; see `handle_linking.link_handle`."""
        try:
            return await handle_linking.link_handle(
                self.bot.user_db, guild, member, user, log=self.logger
            )
        except handle_linking.HandleTakenError as e:
            raise HandleCogError(f'When setting handle for {member.mention}: {e}')
        except handle_linking.HandleLinkError as e:
            raise HandleCogError(str(e))

    async def _set(
        self, ctx: GuildContext, member: discord.Member, user: cf.User
    ) -> handle_linking.LinkResult:
        result = await self._set_from_oauth(ctx.guild, member, user)
        # Their sign-ins with /handle identify, started or waiting on the page,
        # can no longer link anything.
        store = getattr(self.bot, 'oauth_state_store', None)
        if store is not None:
            store.revoke(member.id)
        return result

    @handle.command(brief='Sign in to Codeforces to link your account')
    async def identify(self, ctx: GuildContext) -> None:
        """Link your Codeforces account by signing in to Codeforces.

        You get a sign-in link that works for 5 minutes. After you sign in, a
        page names your Discord account and the server: tick the box that says
        it is yours and press Link there, and you get a message saying whether
        your account was linked. Only you see them: with ;handle identify,
        both come by direct message.

        Examples:
            /handle identify
            ;handle identify
        """
        if not constants.OAUTH_CONFIGURED:
            raise HandleCogError(
                "Signing in to Codeforces isn't set up for this bot. Ask a "
                'moderator to link your handle.'
            )

        if await self.bot.user_db.handles.get_handle(ctx.author.id, ctx.guild.id):
            raise HandleCogError(oauth.ALREADY_LINKED_TEXT)

        self.bot.oauth_state_store.revoke(ctx.author.id)

        # The slash command's interaction tells the member how it went, as
        # privately as this; without one, they hear by direct message.
        state = self.bot.oauth_state_store.create(
            ctx.author.id, ctx.guild.id, interaction=ctx.interaction
        )
        assert constants.OAUTH_CLIENT_ID is not None
        assert constants.OAUTH_REDIRECT_URI is not None
        auth_url = oauth.build_auth_url(
            constants.OAUTH_CLIENT_ID, constants.OAUTH_REDIRECT_URI, state
        )

        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                style=discord.ButtonStyle.link,
                label='Sign in to Codeforces',
                url=auth_url,
            )
        )
        msg = (
            'Press the button to sign in to Codeforces, then confirm on the page'
            ' that names your Discord account. The link works for 5 minutes, and'
            " I'll tell you here how it went."
        )
        if ctx.interaction:
            await ctx.send(msg, view=view, ephemeral=True)
        else:
            try:
                await ctx.author.send(msg, view=view)
                await ctx.send("I've sent you the sign-in link in a direct message.")
            except discord.Forbidden:
                self.bot.oauth_state_store.revoke(ctx.author.id)
                await ctx.send(
                    "I couldn't send you a direct message. Allow direct messages"
                    " from this server's members and try again, or use"
                    ' `/handle identify`.'
                )

    @handle.command(brief="Show a member's Codeforces handle, rating and rank")
    @app_commands.describe(member='The member whose handle to show')
    async def get(self, ctx: GuildContext, member: discord.Member) -> None:
        """Show the Codeforces handle a member has linked, with its rating and
        rank.

        Examples:
            /handle get member:@alice
            ;handle get @alice
        """
        handle = await self.bot.user_db.handles.get_handle(member.id, ctx.guild.id)
        if not handle:
            raise HandleCogError(f"{member.mention} hasn't linked a Codeforces handle.")
        # Codeforces may take longer than the 3 seconds a slash command has
        # to answer, if the account isn't stored: typing defers the answer.
        async with ctx.typing():
            user = await cf_common.linked_account(self.bot.user_db, handle)
        embed = _make_profile_embed(member, user, mode='get')
        await ctx.send(embed=embed)

    @handle.command(brief='Find who linked a Codeforces handle')
    @app_commands.describe(handle='A Codeforces handle, such as tourist')
    async def rget(self, ctx: GuildContext, handle: str) -> None:
        """Find the member of this server who linked a Codeforces handle.

        Examples:
            /handle rget handle:tourist
            ;handle rget tourist
        """
        user_id = await self.bot.user_db.handles.get_user_id(handle, ctx.guild.id)
        if not user_id:
            raise HandleCogError(
                f'No member of this server has linked {markdown.code(handle)}.'
            )
        member = ctx.guild.get_member(user_id)
        if member is None:
            # TLE keeps the handles of members who leave, for if they come back.
            raise HandleCogError(
                f'{markdown.code(handle)} was linked by someone who has left this '
                'server.'
            )
        # Codeforces may take longer than the 3 seconds a slash command has
        # to answer, if the account isn't stored: typing defers the answer.
        async with ctx.typing():
            user = await cf_common.linked_account(self.bot.user_db, handle)
        embed = _make_profile_embed(member, user, mode='get')
        await ctx.send(embed=embed)

    @handle.command(
        brief='Unlink a Codeforces handle from the member who linked it',
        aliases=['unlink'],
    )
    @app_commands.describe(
        handle='The Codeforces handle, or ! and a member, such as !alice'
    )
    async def remove(self, ctx: GuildContext, handle: str) -> None:
        """Unlink a Codeforces handle from the member who linked it, who also
        loses their rank role.

        Name the handle, or the member with ! in front.

        Examples:
            ;handle remove tourist
            ;handle remove !alice
        """
        # One handle: +server would name every handle linked here.
        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, [handle], maxcnt=1
        )
        user_id = await self.bot.user_db.handles.get_user_id(handle, ctx.guild.id)
        if user_id is None:
            raise HandleCogError(
                f'No member of this server has linked {markdown.code(handle)}.'
            )

        await self.bot.user_db.handles.remove_handle(handle, ctx.guild.id)
        member = ctx.guild.get_member(user_id)
        # A member who left the server (TLE keeps their handle) has no roles here.
        if member is not None:
            await self.update_member_rank_role(
                member, cf.UNRATED_RANK, reason='Handle unlinked'
            )
        embed = discord_common.embed_success(f'Unlinked {markdown.code(handle)}.')
        await ctx.send(embed=embed)

    @handle.command(brief='Update your handle after you change it on Codeforces')
    # Each use asks Codeforces; a handle changes about once a year.
    @commands.cooldown(1, UNMAGIC_COOLDOWN_SECONDS, commands.BucketType.user)
    async def unmagic(self, ctx: GuildContext) -> None:
        """Update your linked handle after you change it on Codeforces.

        Codeforces lets you change your handle around each New Year. This finds
        your new handle through your old one, and links it instead.

        Examples:
            /handle unmagic
            ;handle unmagic
        """
        member = ctx.author
        handle = await self.bot.user_db.handles.get_handle(member.id, ctx.guild.id)
        if handle is None:
            discord_common.undo_cooldown(ctx)  # Codeforces wasn't asked
            raise HandleCogError(
                "You haven't linked a Codeforces handle, so there is none to update."
            )
        async with ctx.typing():
            await self._unmagic_handles(ctx, [(member.id, handle)])

    @handle.command(brief='Update every linked handle changed on Codeforces')
    async def unmagic_all(self, ctx: GuildContext) -> None:
        """Update the linked handles of all members who have changed their
        handle on Codeforces, as many do around each New Year.

        Each handle is updated on its own, so one that can't be stops none of
        the others. The reply counts the handles changed, skipped and failed,
        and names each with the reason.

        Examples:
            ;handle unmagic_all
        """
        pairs = await self.bot.user_db.handles.get_handles_for_guild(ctx.guild.id)
        # A moderator's, for every member, so its requests to Codeforces wait
        # their turn.
        async with ctx.typing():
            with cf.waiting_its_turn():
                await self._unmagic_handles(ctx, pairs)

    @handle.command(
        brief='Preview what unmagic would do for the handles you give',
        usage='<handles...> [+skip_filter]',
        with_app_command=False,
    )
    async def unmagic_debug(self, ctx: GuildContext, *args: str) -> None:
        """Show the handle that each handle you give now leads to on
        Codeforces, as ;handle unmagic would see it, without linking anything.

        It lists only the handles that have changed, unless you add
        +skip_filter.

        Examples:
            ;handle unmagic_debug tourist
            ;handle unmagic_debug tourist Petr +skip_filter
        """
        skip_filter = '+skip_filter' in args
        # Each handle once, whatever its case, as Codeforces may answer once
        # for a handle asked for twice; the first spelling is kept.
        distinct: dict[str, str] = {}
        for handle in args:
            if handle != '+skip_filter':
                distinct.setdefault(handle.lower(), handle)
        handles = list(distinct.values())
        if not handles:
            raise HandleCogError('Give at least one handle.')
        handle_cf_user_mapping = await cf.resolve_redirects(handles, skip_filter)

        lines = ['Resolved handles:'] + [
            f'{markdown.escape(handle)} -> {markdown.escape(cf_user.handle)}'
            for handle, cf_user in handle_cf_user_mapping.items()
        ]
        # Many handles pass the length of one embed: as many as it takes.
        embeds = [
            discord_common.embed_success(chunk)
            for chunk in discord_common.chunks(lines, discord_common.DESCRIPTION_LIMIT)
        ]
        for batch in discord_common.embed_batches(embeds):
            await ctx.send(embeds=batch)

    async def _unmagic_handles(
        self, ctx: GuildContext, pairs: builtins.list[tuple[int, str]]
    ) -> None:
        """Link each member of ``pairs``, as (member id, handle), whose account
        Codeforces now answers under another handle to that handle, each on
        its own, and reply with what changed, what was skipped and what failed.

        It is the same account, so the rename doesn't wait for a rank role the
        bot may give: a member here then gets the new rank role if they can,
        and the reply notes why not if they can't.
        """
        guild = ctx.guild
        users = await cf.resolve_redirects(
            [handle for _, handle in pairs], skip_filter=True
        )
        renames = _Renames()
        roles = None
        for user_id, handle in pairs:
            old = markdown.code(handle)
            user = users.get(handle)
            if user is None:
                renames.failed.append(f'{old}: Codeforces has no account by it')
                continue
            if user.handle == handle:
                continue
            new = markdown.code(user.handle)
            try:
                async with self.bot.user_db.transaction():
                    renamed = await self.bot.user_db.handles.rename_handle(
                        user_id, guild.id, handle, user.handle
                    )
                    if renamed:
                        await self.bot.user_db.handles.cache_cf_user(user)
            except db.UniqueConstraintFailed:
                renames.skipped.append(
                    f'{old} \N{RIGHTWARDS ARROW} {new}: another member here has '
                    'linked it'
                )
                continue
            except Exception:
                self.logger.exception(
                    f'Handle {handle} of member {user_id} in server {guild.id} not '
                    f'renamed to {user.handle}'
                )
                renames.failed.append(
                    f'{old} \N{RIGHTWARDS ARROW} {new}: something went wrong'
                )
                continue
            if not renamed:
                renames.skipped.append(f'{old}: it was changed meanwhile')
                continue
            note = ''
            member = guild.get_member(user_id)
            if member is not None:  # one who left has no roles here
                if roles is None:
                    roles = await bot_roles.rank_roles(
                        guild, self.bot.user_db, adopt=True
                    )
                problem = await handle_linking.rank_role_problem(
                    member,
                    user.rank,
                    reason='Codeforces handle renamed',
                    user_db=self.bot.user_db,
                    log=self.logger,
                    roles=roles,
                )
                if problem is not None:
                    note = f' (rank role not given: {problem})'
            renames.changed.append(f'{old} \N{RIGHTWARDS ARROW} {new}{note}')
        await ctx.send(embed=renames.embed())

    @hybrid.command(
        brief='Show the members with the most gitgud points', aliases=['gitgudders']
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def gudgitters(self, ctx: GuildContext) -> None:
        """Show the 10 members of this server with the most gitgud points.

        You earn points by solving the problems that /gitgud gives you.

        Examples:
            /gudgitters
            ;gudgitters
        """
        async with ctx.typing():
            res = await self.bot.user_db.gitgud.get_gudgitters()
            res.sort(key=lambda r: r[1], reverse=True)

            rankings = []
            index = 0
            for user_id, score in res:
                member = ctx.guild.get_member(user_id)
                if member is None:
                    continue
                if score > 0:
                    handle = await self.bot.user_db.handles.get_handle(
                        user_id, ctx.guild.id
                    )
                    if handle is None:
                        continue  # unlinked since
                    user = await self.bot.user_db.handles.fetch_cf_user(handle)
                    if user is None:
                        continue
                    discord_handle = member.display_name
                    rating = user.rating
                    rankings.append((index, discord_handle, handle, rating, score))
                    index += 1
                if index == 10:
                    break

            if not rankings:
                raise HandleCogError(
                    'Nobody here has solved a gitgud problem yet. Get one with '
                    '`/gitgud`, and say you solved it with `/gotgud`.'
                )
            discord_file = get_gudgitters_image(rankings)
        await ctx.send(file=discord_file)

    @handle.command(
        brief="List the server's members with their Codeforces handles",
        with_app_command=False,
    )
    async def list(self, ctx: GuildContext, *countries: str) -> None:
        """List the members of this server who have linked a Codeforces handle,
        highest rated first.

        Name countries to list only the members whose Codeforces profiles give
        one of them. Put a name of several words in quotes.

        Examples:
            ;handle list
            ;handle list Croatia Slovenia
            ;handle list "United Kingdom"
        """
        # An empty argument says nothing.
        country_list = [country.title() for country in countries if country]
        res = await self.bot.user_db.handles.get_cf_users_for_guild(ctx.guild.id)
        users = [
            (member, account.handle, account.rating)
            for account in res
            if not country_list or account.country in country_list
            if (member := ctx.guild.get_member(account.user_id)) is not None
        ]
        if not users:
            if country_list:
                raise HandleCogError(
                    'No member of this server from those countries has linked a '
                    'Codeforces handle.'
                )
            raise HandleCogError(
                'No member of this server has linked a Codeforces handle.'
            )

        users.sort(
            key=lambda x: (1 if x[2] is None else -x[2], x[1])
        )  # Sorting by (-rating, handle)
        title = 'Handles of server members'
        if country_list:
            title += ' from ' + _countries_text(country_list)
        pages = _make_pages(users, title)
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=_PAGINATE_WAIT_TIME,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    async def _update_ranks_all(self, guild: discord.Guild) -> RankRoleReport:
        """Update the rank role of each member of ``guild`` with a linked
        handle; see _update_ranks.
        """
        res = await self.bot.user_db.handles.get_handles_for_guild(guild.id)
        return await self._update_ranks(guild, res)

    async def _update_ranks(
        self, guild: discord.Guild, res: builtins.list[tuple[int, str]]
    ) -> RankRoleReport:
        """Give each member of ``guild`` in ``res``, as (member id, handle),
        the rank role of their Codeforces rating now; members who left are
        skipped.

        A member it can't update, as Codeforces no longer has their handle,
        their rank has no role here, or Discord refuses, is logged and
        counted, and the others are updated all the same. Codeforces' failures
        and bugs raise.
        """
        report = RankRoleReport()
        member_by_handle: dict[str, discord.Member] = {}
        for user_id, handle in res:
            member = guild.get_member(user_id)
            if member is not None:
                member_by_handle[handle] = member
        if not member_by_handle:
            return report
        # By the handle asked for: Codeforces answers a renamed account under
        # its new handle.
        users = await cf.resolve_redirects(
            builtins.list(member_by_handle), skip_filter=True
        )
        await self.bot.user_db.handles.cache_cf_users(builtins.list(users.values()))
        await self._save_renames(guild, member_by_handle, users)

        def not_updated(member: discord.Member, handle: str, reason: _Reason) -> None:
            report.not_updated[reason] += 1
            self.logger.info(
                f'Rank role of member {member.id} ({handle}) in server '
                f'{guild.name} ({guild.id}) not updated: {reason.text}'
            )

        # One choice of the rank roles for the whole server.
        roles = await bot_roles.rank_roles(guild, self.bot.user_db, adopt=True)
        for handle, member in member_by_handle.items():
            user = users.get(handle)
            if user is None:
                not_updated(member, handle, _Reason('handle not found', 'handle'))
                continue
            problem = _rank_role_problem(guild, roles, user.rank)
            if problem is not None:
                not_updated(member, handle, problem)
                continue
            try:
                await self.update_member_rank_role(
                    member, user.rank, reason='Codeforces rank update', roles=roles
                )
            except discord_common.RoleRefused as e:
                # Discord's own words, when it refused.
                cause = e.__cause__
                detail = (
                    cause.text
                    if isinstance(cause, discord.HTTPException)
                    else e.problem.text
                )
                not_updated(
                    member, handle, _Reason(f'refused by Discord ({detail})', 'refused')
                )
                continue
            except discord.Forbidden as e:
                not_updated(
                    member, handle, _Reason(f'refused by Discord ({e.text})', 'refused')
                )
                continue
            except discord.HTTPException as e:
                not_updated(
                    member,
                    handle,
                    _Reason(f'Discord failed ({e.status} {e.text})', 'discord'),
                )
                continue
            report.updated += 1
        return report

    async def _save_renames(
        self,
        guild: discord.Guild,
        member_by_handle: dict[str, discord.Member],
        users: dict[str, cf.User],
    ) -> None:
        """Link each member of ``guild`` whose account Codeforces now answers
        under another handle, its case included, to that handle. One that
        another member here has linked is left as it was, and logged.
        """
        for handle, member in member_by_handle.items():
            user = users.get(handle)
            if user is None or user.handle == handle:
                continue
            where = f'member {member.id} in server {guild.name} ({guild.id})'
            try:
                renamed = await self.bot.user_db.handles.rename_handle(
                    member.id, guild.id, handle, user.handle
                )
            except db.UniqueConstraintFailed:
                self.logger.info(
                    f'Handle {handle} of {where} not renamed to {user.handle}: '
                    'another member there has linked it.'
                )
                continue
            if renamed:
                self.logger.info(
                    f'Handle {handle} of {where} renamed to {user.handle}, as '
                    'Codeforces now calls it.'
                )

    async def _make_rankup_embeds(
        self,
        guild: discord.Guild,
        contest: cf.Contest,
        change_by_handle: dict[str, cf.RatingChange],
    ) -> builtins.list[discord.Embed]:
        """Make an embed containing a list of rank changes and top rating
        increases for the members of this guild.
        """
        user_id_handle_pairs = await self.bot.user_db.handles.get_handles_for_guild(
            guild.id
        )
        member_handle_pairs = [
            (guild.get_member(user_id), handle)
            for user_id, handle in user_id_handle_pairs
        ]

        def ispurg(member: discord.Member) -> bool:
            return discord_common.has_role(member, constants.TLE_PURGATORY)

        # Codeforces' handles ignore case; a stored one may not match it.
        change_by_key = {
            handle.lower(): change for handle, change in change_by_handle.items()
        }
        member_change_pairs = [
            (member, change_by_key[handle.lower()])
            for member, handle in member_handle_pairs
            if member is not None
            and handle.lower() in change_by_key
            and not ispurg(member)
        ]
        if not member_change_pairs:
            raise HandleCogError(
                f'Contest {markdown.code(f"{contest.id} | {contest.name}")}'
                ' was not rated for any member of this server.'
            )

        member_change_pairs.sort(key=lambda pair: pair[1].newRating, reverse=True)
        # The roles that rank updates give: the same choice everywhere.
        roles = await bot_roles.rank_roles(guild, self.bot.user_db, adopt=False)

        def rating_to_displayable_rank(rating: int) -> str:
            return bot_roles.rank_mention(roles, cf.rating2rank(rating).title)

        rank_changes_str = []
        for member, change in member_change_pairs:
            cache = self.bot.cf_cache.rating_changes_cache
            if (
                change.oldRating == 1500
                and len(await cache.get_rating_changes_for_handle(change.handle)) == 1
            ):
                # If this is the user's first rated contest.
                old_role = 'Unrated'
            else:
                old_role = rating_to_displayable_rank(change.oldRating)
            new_role = rating_to_displayable_rank(change.newRating)
            if new_role != old_role:
                profile = markdown.link(
                    change.handle, cf.PROFILE_BASE_URL + change.handle
                )
                rank_change_str = (
                    f'{member.mention} {profile}:'
                    f' {old_role} \N{LONG RIGHTWARDS ARROW} {new_role}'
                )
                rank_changes_str.append(rank_change_str)

        member_change_pairs.sort(
            key=lambda pair: pair[1].newRating - pair[1].oldRating, reverse=True
        )
        top_increases_str = []
        for member, change in member_change_pairs[:_TOP_DELTAS_COUNT]:
            delta = change.newRating - change.oldRating
            if delta <= 0:
                break
            profile = markdown.link(change.handle, cf.PROFILE_BASE_URL + change.handle)
            increase_str = (
                f'{member.mention} {profile}:'
                f' {change.oldRating} \N{HORIZONTAL BAR} **{delta:+}**'
                f' \N{LONG RIGHTWARDS ARROW} {change.newRating}'
            )
            top_increases_str.append(increase_str)

        rank_changes_str = rank_changes_str or ['No rank changes']

        embed_heading = discord.Embed(
            title=markdown.escape(contest.name), url=contest.url, description=''
        )
        embed_heading.set_author(name='Rank updates')
        embeds = [embed_heading]

        for rank_changes_chunk in paginator.chunkify(
            rank_changes_str, _MAX_RATING_CHANGES_PER_EMBED
        ):
            desc = '\n'.join(rank_changes_chunk)
            embed = discord.Embed(description=desc)
            embeds.append(embed)

        top_rating_increases_embed = discord.Embed(
            description='\n'.join(top_increases_str) or 'Nobody got a positive delta :('
        )
        top_rating_increases_embed.set_author(name='Top rating increases')

        embeds.append(top_rating_increases_embed)
        discord_common.set_same_cf_color(embeds)

        return embeds

    @hybrid.group(brief='Show the rank role commands', fallback='show')
    async def roleupdate(self, ctx: GuildContext) -> None:
        """Show the commands that update rank roles, the roles named after
        Codeforces ranks such as Expert, and post members' rank changes after
        contests.

        Examples:
            /roleupdate show
            ;roleupdate
        """
        await ctx.send_help(ctx.command)

    @roleupdate.command(brief="Update every member's rank role from Codeforces now")
    async def now(self, ctx: GuildContext) -> None:
        """Give every member with a linked handle the rank role for their
        current Codeforces rating, in place of any other rank role. The reply
        counts the members it couldn't update, and says why.

        Examples:
            /roleupdate now
            ;roleupdate now
        """
        # An admin's, and refused part way, some members would be left as they
        # were, so its requests to Codeforces wait their turn.
        async with ctx.typing():
            with cf.waiting_its_turn():
                report = await self._update_ranks_all(ctx.guild)
        if not report.total:
            raise HandleCogError(
                'No member of this server has linked a Codeforces handle.'
            )
        if report.failed:
            await ctx.send(embed=discord_common.embed_alert(_not_updated_text(report)))
            return
        await ctx.send(
            embed=discord_common.embed_success(
                'Updated the rank role of every member with a linked handle.'
            )
        )

    @roleupdate.command(brief='Turn automatic rank role updates on or off')
    @app_commands.describe(
        arg='on to update rank roles after each rated contest; off to stop'
    )
    async def auto(self, ctx: GuildContext, arg: Literal['on', 'off']) -> None:
        """Turn automatic rank role updates on or off. While they are on, every
        member's rank role is updated whenever Codeforces publishes the rating
        changes of a contest, and a linked member who rejoins gets theirs.
        While they are off, members keep their rank roles until /roleupdate
        now.

        Examples:
            /roleupdate auto arg:on
            ;roleupdate auto off
        """
        if arg == 'on':
            rc = await self.bot.user_db.rank_updates.enable_auto_role_update(
                ctx.guild.id
            )
            if not rc:
                raise HandleCogError('Automatic rank role updates are already on.')
            await ctx.send(
                embed=discord_common.embed_success(
                    'Automatic rank role updates are on.'
                )
            )
        elif arg == 'off':
            rc = await self.bot.user_db.rank_updates.disable_auto_role_update(
                ctx.guild.id
            )
            if not rc:
                raise HandleCogError('Automatic rank role updates are already off.')
            await ctx.send(
                embed=discord_common.embed_success(
                    'Automatic rank role updates are off.'
                )
            )
        else:
            # Discord offers only on and off, and ;roleupdate auto takes no
            # other value, so only a stray value gets here.
            raise HandleCogError(_CHOICES['roleupdate auto', 'arg'])

    @roleupdate.command(
        name='channel', brief='Post rank changes here after each contest, or stop'
    )
    @app_commands.describe(
        arg='here to post rank changes in this channel after each rated contest; '
        'off to stop'
    )
    async def channel(self, ctx: GuildContext, arg: Literal['here', 'off']) -> None:
        """Choose where this server's rank changes and biggest rating gains
        are posted after each rated contest. With here, they come in this
        channel, until you use off.

        Examples:
            /roleupdate channel arg:here
            ;roleupdate channel off
        """
        if arg == 'here':
            if isinstance(ctx.channel, discord.Thread):
                raise HandleCogError(discord_common.NOT_IN_A_THREAD_MESSAGE)
            await self.bot.user_db.rank_updates.set_rankup_channel(
                ctx.guild.id, ctx.channel.id
            )
            await ctx.send(
                embed=discord_common.embed_success(
                    'Rank changes will be posted in this channel after each rated '
                    'contest.'
                )
            )
        elif arg == 'off':
            rc = await self.bot.user_db.rank_updates.clear_rankup_channel(ctx.guild.id)
            if not rc:
                raise HandleCogError(
                    "Rank changes aren't posted after contests, so there is nothing "
                    'to stop.'
                )
            await ctx.send(
                embed=discord_common.embed_success(
                    'Rank changes will no longer be posted after contests.'
                )
            )
        else:
            # Discord offers only here and off, and ;roleupdate channel takes
            # no other value, so only a stray value gets here.
            raise HandleCogError(_CHOICES['roleupdate channel', 'arg'])

    @roleupdate.command(brief="Post one contest's rank changes here now")
    @app_commands.describe(arg='the ID of the contest whose rank changes to post')
    async def publish(self, ctx: GuildContext, arg: str) -> None:
        """Post this server's rank changes and biggest rating gains in one
        finished contest, in this channel, now. To post them after each rated
        contest, an admin uses /roleupdate channel.

        Examples:
            /roleupdate publish arg:1950
            ;roleupdate publish 1950
        """
        if arg in ('here', 'off'):
            # Choosing the channel was part of this command, and is now an
            # admin's command of its own.
            raise HandleCogError(
                'Choosing the rank-change channel is now its own admin command: '
                f'`/roleupdate channel arg:{arg}`.'
            )
        try:
            contest_id = int(arg)
        except ValueError:
            raise HandleCogError(_CHOICES['roleupdate publish', 'arg'])
        await self._publish_now(ctx, contest_id)

    async def _publish_now(self, ctx: GuildContext, contest_id: int) -> None:
        try:
            contest = self.bot.cf_cache.contest_cache.get_contest(contest_id)
        except ContestNotFound as e:
            raise HandleCogError(f'Contest with ID `{e.contest_id}` not found.')
        if contest.phase != 'FINISHED':
            raise HandleCogError(
                f'Contest {markdown.code(f"{contest_id} | {contest.name}")} has not '
                'finished.'
            )
        # Codeforces may take longer to answer than Discord waits for a slash
        # command's first answer.
        await ctx.defer()
        try:
            changes = await cf.contest.ratingChanges(contest_id=contest_id)
        except cf.RatingChangesUnavailableError:
            changes = None
        if not changes:
            raise HandleCogError(
                'Rating changes are not available for contest'
                f' {markdown.code(f"{contest_id} | {contest.name}")}.'
            )

        change_by_handle = {change.handle: change for change in changes}
        # Members renamed since they linked are matched by their new handle.
        # With the rating changes in hand, the lookup waits its turn: refused
        # for a long queue, it would be logged and leave them out of the post.
        with cf.waiting_its_turn():
            await self._save_renames_before_post(
                ctx.guild, contest.id, change_by_handle, only_if_posted=False
            )
        rankup_embeds = await self._make_rankup_embeds(
            ctx.guild, contest, change_by_handle
        )
        # As answers to the command, in as few messages as Discord allows.
        for batch in discord_common.embed_batches(rankup_embeds):
            await ctx.send(embeds=batch)

    @hybrid.command(brief='Take or drop the ping role for duels or virtual contests')
    @app_commands.describe(
        action='give to take the role, or remove to drop it',
        which='duel for duel pings, or vc for virtual contest pings',
    )
    async def role(self, ctx: GuildContext, action: str, which: str) -> None:
        """Take or drop the role that is pinged about duels, or the one pinged
        about virtual contests.

        Examples:
            /role action:give which:duel
            ;role give duel
            ;role remove vc
        """
        if action not in ('give', 'remove'):
            raise HandleCogError(_CHOICES['role', 'action'])
        if which not in _PING_ROLES:
            raise HandleCogError(_CHOICES['role', 'which'])
        spec = _PING_ROLES[which]
        pings = spec.label
        try:
            role = await bot_roles.choose_role(ctx.guild, spec, self.bot.user_db)
        except bot_roles.RoleChoiceError as e:
            if e.kind == 'missing':
                raise HandleCogError(f'This server has no role for {pings}.')
            raise HandleCogError(str(e))
        author = ctx.author
        if not isinstance(author, discord.Member):
            raise HandleCogError(NOT_A_MEMBER_TEXT)
        has_it = role in author.roles
        if action == 'give':
            if has_it:
                text = f'You already have the role for {pings}.'
                await ctx.send(embed=discord_common.embed_neutral(text))
                return
            # The role may be one that must not be handed out to whoever asks,
            # such as a staff role: give_role checks it. A rank's role it
            # can't tell, as that needs the database.
            rank = await bot_roles.purpose_problem(role, self.bot.user_db)
            if rank is not None:
                raise HandleCogError(
                    f"I can't give you the role for {pings}: {rank}. Ask an admin "
                    'to fix the role.'
                )
            try:
                await discord_common.give_role(
                    author,
                    role,
                    reason=f'Member asked for {pings}',
                    self_service=True,
                )
            except discord_common.RoleRefused as e:
                raise HandleCogError(
                    f"I can't give you the role for {pings}: {e.problem.text}. Ask "
                    'an admin to fix the role.'
                )
            text = f'You now have the role for {pings}.'
        else:
            if not has_it:
                text = f"You don't have the role for {pings}."
                await ctx.send(embed=discord_common.embed_neutral(text))
                return
            await author.remove_roles(role, reason=f'Member asked to stop {pings}')
            text = f'You no longer have the role for {pings}.'
        await ctx.send(embed=discord_common.embed_success(text))

    @discord_common.send_error_if(HandleCogError, cf_common.ResolveHandleError)
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        # An option that takes a choice, left out or given something else on
        # prefix, gets the choices: discord.py's own reply names the option.
        if ctx.command is not None and isinstance(
            error, (commands.MissingRequiredArgument, commands.BadLiteralArgument)
        ):
            choices = _CHOICES.get((ctx.command.qualified_name, error.param.name))
            if choices is not None:
                discord_common.mark_handled(error)
                await self.cog_command_error(ctx, HandleCogError(choices))

    @handle.command(brief='Make another member trusted')
    @app_commands.describe(target_user='The member to make trusted')
    async def refer(self, ctx: GuildContext, target_user: discord.Member) -> None:
        """Make another member trusted. Trusted members can then refer others
        too.

        Neither of you may be in purgatory, and bots can't be made trusted.
        Members who aren't moderators or admins can make 3 members trusted
        in any 24 hours. Each referral is kept, and posted in the staff
        channel, so moderators can see who made whom trusted.

        Examples:
            /handle refer target_user:@alice
            ;handle refer @alice
        """
        guild = ctx.guild
        purgatory_role_name = constants.TLE_PURGATORY
        author = ctx.author
        if not isinstance(author, discord.Member):
            raise HandleCogError(NOT_A_MEMBER_TEXT)

        if target_user == author:
            raise HandleCogError("You can't refer yourself.")
        if target_user.bot:
            raise HandleCogError("Bots can't be made trusted.")

        # Find the Purgatory role
        purgatory_role = discord_common.get_role(guild, purgatory_role_name)
        if purgatory_role is None:
            # This case might indicate a server setup issue, but we proceed as
            # if the user is not in purgatory
            self.logger.warning(
                f"Role '{purgatory_role_name}'"
                f' not found in guild {guild.name} ({guild.id}).'
            )
        elif discord_common.has_role(author, purgatory_role_name):
            # A member put in purgatory may still have the trusted role.
            raise HandleCogError("You're in purgatory, so you can't refer anyone.")
        elif discord_common.has_role(target_user, purgatory_role_name):
            await ctx.send(
                embed=discord_common.embed_alert(
                    f"{target_user.mention} is in purgatory, so they can't be made "
                    'trusted.'
                )
            )
            return

        trusted_role = self._trusted_role(guild)

        # Check if target user already has the role
        if trusted_role in target_user.roles:
            await ctx.send(
                embed=discord_common.embed_neutral(
                    f'{target_user.mention} is already trusted.'
                )
            )
            return

        # Recorded before the role is given, in one step with the count, so
        # that two referrals at once can't both take the last place; dropped
        # again if the role isn't given.
        cap = None if self._is_staff(author) else _REFERRALS_PER_DAY
        claim = await self.bot.user_db.referrals.claim_referral(
            guild.id, author.id, target_user.id, now=time.time(), cap=cap
        )
        if claim.referral_id is None:
            assert claim.free_at is not None
            raise HandleCogError(
                f"You've made {_REFERRALS_PER_DAY} members trusted in the last 24 "
                f'hours. You can refer again <t:{math.ceil(claim.free_at)}:R>.'
            )

        # Grant the Trusted role
        try:
            await discord_common.give_role(
                target_user,
                trusted_role,
                reason=f'Referred by {ctx.author.name} ({ctx.author.id})',
            )
        except discord_common.RoleRefused as e:
            await self.bot.user_db.referrals.drop_referral(claim.referral_id)
            raise HandleCogError(_trusted_refused(e.problem))
        except discord.HTTPException as e:
            await self.bot.user_db.referrals.drop_referral(claim.referral_id)
            self.logger.warning(
                f'Could not make {target_user.id} trusted in guild {guild.id}: {e}'
            )
            raise HandleCogError(
                'Something went wrong while giving the trusted role. Try again later.'
            )
        self.logger.info(
            f'Referral in guild {guild.id}: {ctx.author.id} made {target_user.id} '
            'trusted.'
        )
        # The post waits on Discord once more, which may take longer than a
        # slash command may wait for its first answer. Deferring only now
        # keeps every refusal above private, as the error handler sends it.
        await ctx.defer()
        # Staff hear of it first, so that a reply that fails doesn't keep a
        # referral that counted from them.
        await self._post_to_staff_channel(
            guild,
            f'{ctx.author.mention} made {target_user.mention} trusted with '
            '`handle refer`.',
        )
        await ctx.send(
            f'{target_user.mention} is now trusted, referred by {ctx.author.mention}.'
        )

    @handle.command(brief='Take the trusted role, and list who the member referred')
    @app_commands.describe(member='The member to take the trusted role from')
    async def untrust(
        self, ctx: GuildContext, member: discord.Member | discord.User
    ) -> None:
        """Take the trusted role from a member. Then list who made them
        trusted and the members they made trusted, who keep the role: take it
        from them one by one if need be. Someone who has left the server, by
        mention or ID, has no role to take, but the list still shows.

        Examples:
            ;handle untrust @alice
            ;handle untrust 123456789012345678
        """
        guild = ctx.guild
        trusted_role = self._trusted_role(guild)
        in_server = guild.get_member(member.id)
        if in_server is None:
            headline = f"<@{member.id}> isn't in the server."
            was_trusted = False
        elif trusted_role in in_server.roles:
            member = in_server
            # The bot takes only a role it would give: never one that is also
            # TLE's admin, moderator, purgatory or developer role, which an
            # admin may have chosen as the trusted role by mistake.
            problem = discord_common.grantable_problem(trusted_role, guild.me)
            if problem is not None:
                raise HandleCogError(_trusted_not_taken(problem))
            try:
                await member.remove_roles(
                    trusted_role,
                    reason=f'Untrusted by {ctx.author.name} ({ctx.author.id})',
                )
            except discord.Forbidden:
                raise HandleCogError(_TRUSTED_ROLE_NOT_TAKEN)
            except discord.HTTPException as e:
                self.logger.warning(
                    f'Could not take the trusted role from {member.id} in guild '
                    f'{guild.id}: {e}'
                )
                raise HandleCogError(
                    'Something went wrong while taking the trusted role. Try again '
                    'later.'
                )
            self.logger.info(
                f'Untrust in guild {guild.id}: {ctx.author.id} took the trusted '
                f'role from {member.id}.'
            )
            headline = f'<@{member.id}> is no longer trusted.'
            was_trusted = True
        else:
            headline = f"<@{member.id}> isn't trusted."
            was_trusted = False
        await self._send_referrals(ctx, member.id, headline, trusted_role, was_trusted)

    @handle.command(brief='Show who made a member trusted, and who they referred')
    @app_commands.describe(member='The member whose referrals to show')
    async def referrals(
        self, ctx: GuildContext, member: discord.Member | discord.User
    ) -> None:
        """Show who made a member trusted with `handle refer`, and the
        members they made trusted. For someone who has left the server, give
        their mention or ID.

        Examples:
            ;handle referrals @alice
            ;handle referrals 123456789012345678
        """
        trusted_role = self._trusted_role(ctx.guild)
        in_server = ctx.guild.get_member(member.id)
        if in_server is None:
            headline = f"<@{member.id}> isn't in the server."
            trusted = False
        elif trusted_role in in_server.roles:
            headline = f'<@{member.id}> is trusted.'
            trusted = True
        else:
            headline = f"<@{member.id}> isn't trusted."
            trusted = False
        await self._send_referrals(ctx, member.id, headline, trusted_role, trusted)

    async def _send_referrals(
        self,
        ctx: GuildContext,
        member_id: int,
        headline: str,
        trusted_role: discord.Role,
        had_role: bool,
    ) -> None:
        """Answer with ``headline``, who made member ``member_id`` trusted
        with ;handle refer, and whom they made trusted, a page at a time.
        ``had_role`` is whether they have the trusted role, or had it until
        now.
        """
        guild = ctx.guild
        user_db = self.bot.user_db
        made_by = await user_db.referrals.referrals_of(guild.id, member_id)
        made = await user_db.referrals.referrals_by(guild.id, member_id)
        if made_by:
            latest = made_by[0]
            intro = (
                f'Made trusted by <@{latest.referrer_id}> '
                f'<t:{int(latest.referred_at)}:R>.'
            )
        elif had_role:
            intro = (
                'No referral made them trusted: they got the role another way, or '
                'before referrals were kept.'
            )
        else:
            intro = 'No referral made them trusted.'

        if not made:
            lines = ['They have referred nobody.']
        else:
            lines = [f'They have referred {len(made)}:']
            for referral in made:
                target = guild.get_member(referral.target_id)
                if target is None:
                    now = 'has left the server'
                elif trusted_role in target.roles:
                    now = 'still trusted'
                else:
                    now = 'no longer trusted'
                lines.append(
                    f'- <@{referral.target_id}> <t:{int(referral.referred_at)}:R>, '
                    f'{now}'
                )
        head = f'{headline}\n{intro}\n\n{lines[0]}'
        items = lines[1:]
        chunks = paginator.chunkify(items, _REFERRALS_PER_PAGE) or [[]]
        pages = [
            (
                None,
                discord_common.embed_neutral('\n'.join([head, *chunk])),
            )
            for chunk in chunks
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=_PAGINATE_WAIT_TIME,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    def _is_staff(self, member: discord.Member) -> bool:
        """Whether ``member`` is a moderator or admin, as the access rules
        count them; without an access service, by the staff roles and Manage
        Server.
        """
        access = getattr(self.bot, 'access', None)
        if access is not None:
            return satisfies(access.asker(member), Who.MODERATOR)
        return (
            member.guild_permissions.manage_guild
            or discord_common.has_staff_role(member, 'admin')
            or discord_common.has_staff_role(member, 'moderator')
        )

    def _staff_channel(
        self, guild: discord.Guild
    ) -> discord.abc.GuildChannel | discord.Thread | None:
        """The server's staff channel, or None if it has none, it is gone, or
        its access settings need repair.
        """
        access = getattr(self.bot, 'access', None)
        if access is None:
            return None
        settings = access.guild_access(guild.id)
        if settings.broken or settings.staff_channel is None:
            return None
        return guild.get_channel(settings.staff_channel)

    async def _post_to_staff_channel(self, guild: discord.Guild, text: str) -> None:
        """Post ``text`` in the staff channel, pinging nobody. If there is no
        staff channel, or the bot can't post there, it is left out: what it
        reports has happened already.
        """
        channel = self._staff_channel(guild)
        if channel is None:
            return
        if not isinstance(channel, discord.abc.Messageable):
            # A forum takes posts only as threads of their own.
            self.logger.warning(
                f"Can't post in the staff channel {channel.id} of guild {guild.id}: "
                "it doesn't take messages."
            )
            return
        permissions = channel.permissions_for(guild.me)
        if not (permissions.send_messages and permissions.embed_links):
            self.logger.warning(
                f"Can't post in the staff channel {channel.id} of guild {guild.id}."
            )
            return
        try:
            await channel.send(
                embed=discord_common.embed_neutral(text),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as e:
            self.logger.warning(
                f'Could not post in the staff channel of guild {guild.id}: {e}'
            )

    @handle.command(brief='Make members who joined before 21 April 2025 trusted')
    async def grandfather(self, ctx: GuildContext) -> None:
        """Make every member who joined before 21 April 2025 trusted, unless
        they are in purgatory.

        Examples:
            ;handle grandfather
        """
        guild = ctx.guild
        purgatory_role_name = constants.TLE_PURGATORY

        trusted_role = self._trusted_role(guild)

        purgatory_role = discord_common.get_role(guild, purgatory_role_name)
        # If Purgatory role doesn't exist, we assume no one has it.
        if purgatory_role is None:
            self.logger.warning(
                f"Role '{purgatory_role_name}'"
                f' not found in guild {guild.name} ({guild.id}).'
                f' Proceeding without Purgatory check.'
            )

        # The date when this code was added.
        # April 20 was o3's first contest.
        cutoff_date = dt.datetime(2025, 4, 21, 0, 0, 0, tzinfo=dt.timezone.utc)

        added_count = 0
        skipped_purgatory = 0
        skipped_already_trusted = 0
        skipped_join_date = 0
        processed_count = 0
        http_failure_count = 0

        # Create a list to avoid issues if members leave/join during processing
        members_to_process = list(guild.members)

        status_message = await ctx.send(
            f'Checking {len(members_to_process)} members, to make those who joined '
            'before 21 April 2025 trusted…'
        )

        for i, member in enumerate(members_to_process):
            processed_count += 1
            if i % 100 == 0 and i > 0:
                await status_message.edit(
                    content=f'Checked {i} of {len(members_to_process)} members…'
                )

            if purgatory_role is not None and discord_common.has_role(
                member, purgatory_role_name
            ):
                # User has purgatory role so is not eligible, skip
                skipped_purgatory += 1
                continue

            if member.joined_at is None:
                # Cannot determine join date, skip
                skipped_join_date += 1
                continue

            # Make member.joined_at timezone-aware
            # (assuming it's UTC, which discord.py uses)
            member_joined_at_aware = member.joined_at.replace(tzinfo=dt.timezone.utc)

            if member_joined_at_aware >= cutoff_date:
                # User joined too late to be eligible, skip
                skipped_join_date += 1
                continue

            if trusted_role in member.roles:
                # User already trusted, skip
                skipped_already_trusted += 1
                continue

            # Eligible for Trusted role, try to grant it
            try:
                await discord_common.give_role(
                    member,
                    trusted_role,
                    reason='Grandfather clause: Joined before 2025-04-21 and not in Purgatory',  # noqa: E501
                )
                added_count += 1
                # Short delay to avoid hitting rate limits on large servers
                await asyncio.sleep(0.1)
            except discord_common.RoleRefused as e:
                await ctx.send(
                    embed=discord_common.embed_alert(
                        f'{_trusted_refused(e.problem)} I stopped there. Made '
                        f'trusted so far: {added_count}.'
                    )
                )
                return  # Stop processing if the role can't be given
            except discord.HTTPException as e:
                self.logger.warning(
                    f'Failed to assign the trusted role {trusted_role.id} to'
                    f' {member.display_name} ({member.id}): {e}'
                )
                http_failure_count += 1

        summary_message = (
            f'Done: I checked {processed_count} members.\n'
            f'- Made trusted: {added_count}\n'
            f'- Already trusted: {skipped_already_trusted}\n'
            f'- Joined on or after 21 April 2025, or unknown: {skipped_join_date}\n'
            f'- Could not be made trusted: {http_failure_count}\n'
        )
        if purgatory_role:
            summary_message += f'- In purgatory: {skipped_purgatory}\n'

        await status_message.edit(content=summary_message)

    @staticmethod
    def _trusted_role(guild: discord.Guild) -> discord.Role:
        """The trusted role: the one the server chose, or else the one
        TLE_TRUSTED names (``discord_common.staff_role``). If there is none,
        or several share its name, HandleCogError says so.
        """
        role = discord_common.staff_role(guild, 'trusted')
        if role is not None:
            return role
        if discord_common.staff_role_shared(guild, 'trusted'):
            raise HandleCogError(_SHARED_TRUSTED_ROLE)
        raise HandleCogError(_NO_TRUSTED_ROLE)


def _trusted_refused(problem: discord_common.RoleProblem) -> str:
    """Why the trusted role can't be given, with what to do about it."""
    if problem.kind == 'discord':
        return _TRUSTED_ROLE_REFUSED
    return (
        f"I can't give the trusted role: {problem.text}. Ask an admin to fix the role."
    )


def _trusted_not_taken(problem: discord_common.RoleProblem) -> str:
    """Why the trusted role can't be taken away, with what to do about it."""
    if problem.kind == 'above':
        return _TRUSTED_ROLE_NOT_TAKEN
    return (
        f"I won't take the trusted role: {problem.text}. Ask an admin to fix the role."
    )


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Handles(bot))
