import asyncio
import logging
import math
import random
import time
from collections import defaultdict, namedtuple
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import discord
from discord import app_commands
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tle import constants
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    graph_common as gc,
    hybrid,
    markdown,
    paginator,
    table,
)
from tle.util.cache import ContestNotFound
from tle.util.context import GuildContext
from tle.util.db.user_db_conn import (
    DUEL_EXPIRY_TIME,
    DatabaseDisabledError,
    Duel,
    DuelType,
    DuelistBusyError,
    Winner,
)

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

logger = logging.getLogger(__name__)

_DUEL_INVALIDATE_TIME = 2 * 60
_DUEL_EXPIRY_TIME = DUEL_EXPIRY_TIME
# After a challenge was declined, withdrawn or expired, its challenger waits
# this long to challenge the same member again, so that nobody is pinged by
# challenge after challenge. The other member can challenge back at once.
_RECHALLENGE_WAIT = 10 * 60
# How long after a challenge is accepted its duel starts, in seconds.
_DUEL_START_DELAY = 15
_NOT_PENDING = 'This challenge was already accepted, declined, withdrawn or expired.'
_DUEL_RATING_DELTA = -400
_DUEL_NO_DRAW_TIME = 10 * 60
_ELO_CONSTANT = 60
# The lowest and highest ratings that Codeforces gives a problem, and every
# rating that a challenge accepts, by its text: the rule ;gimme follows too.
_MIN_PROBLEM_RATING = cf_common.MIN_PROBLEM_RATING
_MAX_PROBLEM_RATING = cf_common.MAX_PROBLEM_RATING
_PROBLEM_RATINGS = cf_common.PROBLEM_RATINGS
# The most duels that duel recent lists.
_RECENT_DUELS = 7

DuelRank = namedtuple('DuelRank', 'low high title title_abbr color_graph color_embed')

DUEL_RANKS = (
    DuelRank(-(10**9), 1300, 'Newbie', 'N', '#CCCCCC', 0x808080),
    DuelRank(1300, 1400, 'Pupil', 'P', '#77FF77', 0x008000),
    DuelRank(1400, 1500, 'Specialist', 'S', '#77DDBB', 0x03A89E),
    DuelRank(1500, 1600, 'Expert', 'E', '#AAAAFF', 0x0000FF),
    DuelRank(1600, 1700, 'Candidate Master', 'CM', '#FF88FF', 0xAA00AA),
    DuelRank(1700, 1800, 'Master', 'M', '#FFCC88', 0xFF8C00),
    DuelRank(1800, 1900, 'International Master', 'IM', '#FFBB55', 0xF57500),
    DuelRank(1900, 2000, 'Grandmaster', 'GM', '#FF7777', 0xFF3030),
    DuelRank(2000, 2100, 'International Grandmaster', 'IGM', '#FF3333', 0xFF0000),
    DuelRank(2100, 10**9, 'Legendary Grandmaster', 'LGM', '#AA0000', 0xCC0000),
)


def rating2rank(rating: int) -> DuelRank | None:
    for rank in DUEL_RANKS:
        if rank.low <= rating < rank.high:
            return rank
    return None


class DuelCogError(commands.CommandError):
    pass


def elo_prob(player: float, opponent: float) -> float:
    return (1 + 10 ** ((opponent - player) / 400)) ** -1


def elo_delta(player: float, opponent: float, win: float) -> float:
    return _ELO_CONSTANT * (win - elo_prob(player, opponent))


def _parse_challenge_rating(args: Iterable[str]) -> int | None:
    """The rating among the arguments of a challenge; None if there is none.

    Raises ``DuelCogError`` for anything else that isn't a tag.
    """
    # An empty argument says nothing.
    words = [arg for arg in args if arg and not arg.startswith(('+', '~'))]
    if not words:
        return None
    if len(words) > 1 or words[0] not in _PROBLEM_RATINGS:
        raise DuelCogError(
            'Give at most one rating, a multiple of 100 from'
            f' {_MIN_PROBLEM_RATING} to {_MAX_PROBLEM_RATING}.'
            ' Tags start with + or ~.'
        )
    return _PROBLEM_RATINGS[words[0]]


def check_if_allow_self_register(ctx: GuildContext) -> bool:
    if not constants.ALLOW_DUEL_SELF_REGISTER:
        raise DuelCogError(
            'Self-registration is switched off. Ask a moderator to register you.'
        )
    return True


async def _refuse_elsewhere(
    bot: 'TLEBot',
    origin_guild_id: int | None,
    guild: discord.Guild,
    what: str,
    user_id: int,
) -> None:
    """Refuse to act on ``what``, a duel or challenge given in server
    ``origin_guild_id``, in ``guild`` for member ``user_id``, unless it may be
    (see ``discord_common.elsewhere_refusal``).
    """
    refusal = await discord_common.elsewhere_refusal(
        bot, origin_guild_id, guild.id, what, user_id=user_id
    )
    if refusal is not None:
        raise DuelCogError(refusal)


def _are_members(guild: discord.Guild, *user_ids: int) -> bool:
    """Whether every one of ``user_ids`` is a member of ``guild``.

    Duels given before migration 8 don't record their server, so a server's
    lists of duels hold those whose two duelists are its members.
    """
    return all(guild.get_member(user_id) is not None for user_id in user_ids)


@dataclass(frozen=True)
class _Duelist:
    """A duelist as a server shows them: a member of it, or someone who left it
    or is only in another server, by the handle they linked in it (kept after
    they leave), else by their ID. Never a mention of someone who isn't a
    member, so no one is pinged.
    """

    user_id: int
    member: discord.Member | None
    handle: str | None

    @property
    def link(self) -> str:
        """Their handle, linked to their Codeforces profile; else, for a
        member, their name; else their ID.
        """
        if self.handle is not None:
            return markdown.link(self.handle, cf.PROFILE_BASE_URL + self.handle)
        if self.member is not None:
            return markdown.escape(self.member.display_name)
        return f'member {self.user_id}'

    @property
    def mention(self) -> str:
        """A mention of a member of the server; else ``link``."""
        return self.member.mention if self.member is not None else self.link

    @property
    def name(self) -> str:
        """Plain text, for an embed field's name or a table."""
        if self.member is not None:
            return self.member.display_name
        return self.handle if self.handle is not None else f'member {self.user_id}'


def _duel_problem(
    bot: 'TLEBot', name: str, contest_id: int | None, index: Any
) -> cf.Problem:
    """The problem of a duel: from the cache, or, if the cache no longer has
    it, from what the duel stored, without a rating.
    """
    # The index is stored in a column of numbers, but is text, such as 'A'.
    index = None if index is None else str(index)
    problem: cf.Problem | None = bot.cf_cache.problem_cache.find(
        name, contest_id, index
    )
    if problem is not None:
        return problem
    return cf.Problem(contest_id, None, str(index), name, 'PROGRAMMING', None, None, [])


def _problem_link(problem: cf.Problem, *, bold: bool = False) -> str:
    """The problem's name, linked to it, with its rating if it has one."""
    if problem.contestId is None:
        shown = markdown.escape(problem.name)
    else:
        shown = markdown.link(problem.name, problem.url)
    if bold:
        shown = f'**{shown}**'
    return shown if problem.rating is None else f'{shown} [{problem.rating}]'


def _problem_embed(bot: 'TLEBot', problem: cf.Problem) -> discord.Embed:
    """The embed that starts a duel: the problem, its contest and rating, each
    if it is known.
    """
    title = markdown.escape(f'{problem.index}. {problem.name}')
    try:
        contest = bot.cf_cache.contest_cache.get_contest(problem.contestId)
    except ContestNotFound:
        description = None
    else:
        description = markdown.escape(contest.name)
    embed = discord.Embed(title=title, url=problem.url, description=description)
    if problem.rating is not None:
        embed.add_field(name='Rating', value=problem.rating)
    return embed


Send = Callable[..., Awaitable[Any]]


class DuelChallengeView(discord.ui.View):
    """The Accept, Decline and Withdraw buttons of a challenge to a duel.

    Each button counts as its command (duel accept, duel decline or duel
    withdraw) for the access rules: who may use it, and whether this server
    switched it off. Channels don't count, as the challenge was posted where
    duels are allowed. Each does what its command does, through the cog.

    Only the buttons time out here: the cog expires the challenge itself, even
    after a restart, when these buttons no longer work.
    """

    def __init__(
        self,
        cog: 'Dueling',
        duelid: int,
        challenger_id: int,
        challengee_id: int,
        problem: cf.Problem,
        *,
        expires_at: float,
        timeout: float,
    ) -> None:
        super().__init__(timeout=timeout)
        self.cog = cog
        self.duelid = duelid
        self.challenger_id = challenger_id
        self.challengee_id = challengee_id
        self.problem = problem
        self.expires_at = expires_at
        self.message: discord.Message | None = None

    async def _disable_all(self, interaction: discord.Interaction) -> None:
        discord_common.disable_items(self)
        await interaction.response.edit_message(view=self)
        self.stop()

    async def _run(
        self, interaction: discord.Interaction, flow: Awaitable[None]
    ) -> None:
        """Run a button's flow, posting why it was refused, as its command would."""
        try:
            await flow
        except DuelCogError as refused:
            await interaction.channel.send(  # type: ignore[union-attr]  # a button is on a message, whose channel takes messages
                embed=discord_common.embed_alert(refused)
            )

    @staticmethod
    def _guild(interaction: discord.Interaction) -> discord.Guild:
        """The server of the challenge, whose message the button is on."""
        guild = interaction.guild
        assert guild is not None  # a duel's view is only ever posted in a server
        return guild

    @discord.ui.button(label='Accept', style=discord.ButtonStyle.success)
    async def accept_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'duel accept'):
            return
        if interaction.user.id != self.challengee_id:
            await interaction.response.send_message(
                'Only the challenged user can accept.',
                ephemeral=True,
            )
            return
        guild = self._guild(interaction)
        await self._disable_all(interaction)
        await self._run(
            interaction,
            self.cog.accept_challenge(
                guild,
                self.duelid,
                self.challenger_id,
                self.challengee_id,
                self.problem,
                self.expires_at,
                interaction.channel.send,  # type: ignore[union-attr]  # a button is on a message, whose channel takes messages
            ),
        )

    @discord.ui.button(label='Decline', style=discord.ButtonStyle.danger)
    async def decline_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'duel decline'):
            return
        if interaction.user.id != self.challengee_id:
            await interaction.response.send_message(
                'Only the challenged user can decline.',
                ephemeral=True,
            )
            return
        guild = self._guild(interaction)
        await self._disable_all(interaction)
        await self._run(
            interaction,
            self.cog.end_challenge(
                guild,
                self.duelid,
                self.challenger_id,
                self.challengee_id,
                Duel.DECLINED,
                interaction.channel.send,  # type: ignore[union-attr]  # a button is on a message, whose channel takes messages
            ),
        )

    @discord.ui.button(label='Withdraw', style=discord.ButtonStyle.secondary)
    async def withdraw_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        if not await discord_common.button_allowed(interaction, 'duel withdraw'):
            return
        if interaction.user.id != self.challenger_id:
            await interaction.response.send_message(
                'Only the challenger can withdraw.',
                ephemeral=True,
            )
            return
        guild = self._guild(interaction)
        await self._disable_all(interaction)
        await self._run(
            interaction,
            self.cog.end_challenge(
                guild,
                self.duelid,
                self.challenger_id,
                self.challengee_id,
                Duel.WITHDRAWN,
                interaction.channel.send,  # type: ignore[union-attr]  # a button is on a message, whose channel takes messages
            ),
        )

    async def on_timeout(self) -> None:
        discord_common.disable_items(self)
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass  # deleted, say: the challenge expires all the same


# Where a challenge's expiry is announced, and what is said: none after a
# restart, when the challenge's channel isn't known.
_Notice = tuple[discord.abc.Messageable, str] | None


@dataclass
class _Expiry:
    """A challenge's timer, and what it announces."""

    task: 'asyncio.Task[None]'
    notice: _Notice


class Dueling(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot
        self.converter: commands.MemberConverter = commands.MemberConverter()
        # The timer of each pending challenge, by duel id.
        self._expiries: dict[int, _Expiry] = {}

    async def cog_load(self) -> None:
        """Expire the challenges whose time ran out while the bot was down,
        and time the others: their buttons are gone, but their commands work.
        """
        try:
            pending = await self.bot.user_db.get_pending_duels()
        except DatabaseDisabledError:
            return  # --nodb: there are no duels
        now = time.time()
        for duel in pending:
            if duel.expires_at is None or duel.expires_at <= now:
                # It ended when its time ran out, while the bot was down.
                ended = now if duel.expires_at is None else duel.expires_at
                await self.bot.user_db.cancel_duel(duel.id, Duel.EXPIRED, ended)
            else:
                self._time_expiry(duel.id, duel.expires_at, None)

    async def cog_unload(self) -> None:
        for expiry in self._expiries.values():
            expiry.task.cancel()
        self._expiries.clear()

    def _time_expiry(self, duelid: int, expires_at: float, notice: _Notice) -> None:
        """Expire challenge ``duelid`` at ``expires_at``, announcing it with
        ``notice``, in place of any timer it had.
        """
        self._stop_expiry(duelid)
        task = asyncio.create_task(self._expire(duelid, expires_at, notice))
        self._expiries[duelid] = _Expiry(task, notice)

        def forget(done: 'asyncio.Task[None]') -> None:
            expiry = self._expiries.get(duelid)
            if expiry is not None and expiry.task is done:
                del self._expiries[duelid]

        task.add_done_callback(forget)

    def _stop_expiry(self, duelid: int) -> _Notice:
        """Stop the timer of challenge ``duelid``; what it would announce."""
        expiry = self._expiries.pop(duelid, None)
        if expiry is None:
            return None
        expiry.task.cancel()
        return expiry.notice

    async def _expire(self, duelid: int, expires_at: float, notice: _Notice) -> None:
        # Background work, though duel challenge started it.
        cf.calls_in_background()
        await asyncio.sleep(max(0.0, expires_at - time.time()))
        try:
            # Nothing, if it was accepted, declined or withdrawn meanwhile.
            expired = await self.bot.user_db.cancel_duel(duelid, Duel.EXPIRED)
            if expired and notice is not None:
                channel, text = notice
                await channel.send(embed=discord_common.embed_alert(text))
        except Exception:
            logger.warning('Could not expire the challenge %d', duelid, exc_info=True)

    async def _duelist(self, guild: discord.Guild, user_id: int) -> _Duelist:
        handle = await self.bot.user_db.get_handle(user_id, guild.id)
        return _Duelist(user_id, guild.get_member(user_id), handle)

    async def _duelists(
        self, guild: discord.Guild, user_ids: Iterable[int]
    ) -> dict[int, _Duelist]:
        """Each of ``user_ids`` as ``guild`` shows them, each looked up once."""
        return {
            user_id: await self._duelist(guild, user_id)
            for user_id in dict.fromkeys(user_ids)
        }

    async def _judging_handle(self, duelist: _Duelist) -> str:
        """The handle whose submissions decide the duelist's result.

        The one they linked in this server, kept if they left it; else, for
        someone only in other servers, the one they linked there, if they
        linked one account only. Otherwise the duel can't be judged here.
        """
        if duelist.handle is not None:
            return duelist.handle
        handles: dict[str, str] = {
            handle.lower(): handle
            for handle in await self.bot.user_db.get_handles_anywhere(duelist.user_id)
        }
        if len(handles) == 1:
            return next(iter(handles.values()))
        raise DuelCogError(
            f'{duelist.mention} has no Codeforces handle linked in this server,'
            " so the duel can't be judged here."
        )

    async def accept_challenge(
        self,
        guild: discord.Guild,
        duelid: int,
        challenger_id: int,
        challengee_id: int,
        problem: cf.Problem,
        expires_at: float,
        send: Send,
    ) -> None:
        """Start a challenge's duel, after the start delay; ;duel accept and
        the Accept button.

        A challenge no longer pending, accepted already or ended, is refused
        before anything is said. Its timer is held meanwhile, so that it can't
        expire once accepted, and set again if something fails before the
        duel starts.
        """
        challenger = await self._duelist(guild, challenger_id)
        challengee = await self._duelist(guild, challengee_id)
        embed = _problem_embed(self.bot, problem)
        pending = await self.bot.user_db.check_duel_accept(challengee_id)
        if pending is None or pending.id != duelid:
            raise DuelCogError(_NOT_PENDING)
        await _refuse_elsewhere(
            self.bot, pending.guild_id, guild, 'This challenge', challengee_id
        )
        notice = self._stop_expiry(duelid)
        try:
            await send(
                f'Duel between {challenger.mention} and {challengee.mention}'
                f' starting in {_DUEL_START_DELAY} seconds!'
            )
            await asyncio.sleep(_DUEL_START_DELAY)
            started = await self.bot.user_db.start_duel(duelid, time.time()) == 1
        except BaseException:
            # Still pending: it expires on time.
            self._time_expiry(duelid, expires_at, notice)
            raise
        if not started:
            # Declined or withdrawn meanwhile, or accepted twice at once.
            raise DuelCogError(_NOT_PENDING)
        await send(
            f'Starting duel: {challenger.mention} vs {challengee.mention}', embed=embed
        )

    async def end_challenge(
        self,
        guild: discord.Guild,
        duelid: int,
        challenger_id: int,
        challengee_id: int,
        status: Duel,
        send: Send,
    ) -> None:
        """Decline or withdraw a challenge; their commands and buttons."""
        challenger = await self._duelist(guild, challenger_id)
        challengee = await self._duelist(guild, challengee_id)
        if await self.bot.user_db.cancel_duel(duelid, status) == 0:
            raise DuelCogError('This duel has already been resolved.')
        self._stop_expiry(duelid)
        if status == Duel.DECLINED:
            text = f'{challengee.mention} declined a challenge by {challenger.mention}.'
        else:
            text = f'{challenger.mention} withdrew a challenge to {challengee.mention}.'
        await send(embed=discord_common.embed_alert(text))

    async def _complete_duel(
        self,
        duelid: int,
        win_status: Winner,
        winner: _Duelist,
        loser: _Duelist,
        finish_time: float,
        score: float,
        dtype: DuelType,
    ) -> discord.Embed | None:
        """End the duel, changing the ratings if it is official; the embed of
        the change, built from what is already known, so nothing can fail
        once the duel has ended.
        """
        user_db = self.bot.user_db
        # The ratings that the change is reckoned from can't change before it
        # is made.
        async with user_db.transaction():
            winner_r = await user_db.get_duel_rating(winner.user_id)
            loser_r = await user_db.get_duel_rating(loser.user_id)
            delta = round(elo_delta(winner_r, loser_r, score))
            rc = await user_db.complete_duel(
                duelid,
                win_status,
                finish_time,
                winner.user_id,
                loser.user_id,
                delta,
                dtype,
            )
        if rc == 0:
            # Its other duelist ended it first, or it was invalidated.
            raise DuelCogError('This duel has already ended.')

        if dtype == DuelType.UNOFFICIAL:
            return None

        desc = f'Rating change after **{winner.link}** vs **{loser.link}**:'
        embed = discord_common.cf_color_embed(description=desc)
        embed.add_field(
            name=markdown.escape(winner.name),
            value=f'{winner_r} -> {winner_r + delta}',
            inline=False,
        )
        embed.add_field(
            name=markdown.escape(loser.name),
            value=f'{loser_r} -> {loser_r - delta}',
            inline=False,
        )
        return embed

    @hybrid.group(brief='Show the duel commands', fallback='show')
    async def duel(self, ctx: GuildContext) -> None:
        """Show the duel commands.

        In a duel, two members race to solve the same Codeforces problem, and
        the first to solve it wins. Register with /duel selfregister, or ask a
        moderator to register you if self-registration is switched off, then
        challenge someone with ;duel challenge.

        Examples:
            /duel show
            ;duel
        """
        await ctx.send_help(ctx.command)

    @duel.command(brief='Register a member as a duelist')
    @app_commands.describe(member='The member to register')
    async def register(self, ctx: GuildContext, member: discord.Member) -> None:
        """Register a member as a duelist, so that they can take part in duels.

        Examples:
            ;duel register @alice
        """
        rc = await self.bot.user_db.register_duelist(member.id)
        if rc == 0:
            raise DuelCogError(f'{member.mention} is already a registered duelist.')
        await ctx.send(f'{member.mention} successfully registered as a duelist.')

    @duel.command(brief='Register yourself as a duelist')
    @commands.check(check_if_allow_self_register)
    async def selfregister(self, ctx: GuildContext) -> None:
        """Register yourself as a duelist, so that you can take part in duels,
        if the bot allows it; otherwise ask a moderator to register you. Link
        your Codeforces account with /link codeforces first.

        Examples:
            /duel selfregister
        """
        if not await self.bot.user_db.get_handle(ctx.author.id, ctx.guild.id):
            raise DuelCogError(
                f'{ctx.author.mention}, link your Codeforces account with'
                ' `/link codeforces` before you register as a duelist.'
            )
        rc = await self.bot.user_db.register_duelist(ctx.author.id)
        if rc == 0:
            raise DuelCogError(f'{ctx.author.mention} is already a registered duelist.')
        await ctx.send(f'{ctx.author.mention} successfully registered as a duelist.')

    # The help quotes the constants above, so it is an f-string passed as
    # help=, not a docstring. A challenge asks Codeforces for both duelists'
    # submissions, so it has a cooldown, which a mistyped one doesn't spend.
    @duel.command(
        brief='Challenge a member to a duel',
        usage='<opponent> [rating] [+tag...] [~tag...]',
        with_app_command=False,
        cooldown_after_parsing=True,
        help=f"""Challenge a member to a duel on a Codeforces problem that neither
        of you has solved, rated about {-_DUEL_RATING_DELTA} below the lower of
        your Codeforces ratings unless you give a rating: a multiple of 100 from
        {_MIN_PROBLEM_RATING} to {_MAX_PROBLEM_RATING}. A higher rating, or tags
        to include (+tag) or leave out (~tag), make the duel unofficial: it
        changes no duel ratings. The challenge expires after
        {cf_common.pretty_time_format(_DUEL_EXPIRY_TIME)}.

        Examples:
            ;duel challenge @alice
            ;duel challenge @alice 1600
            ;duel challenge @alice +greedy ~math
        """,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def challenge(
        self, ctx: GuildContext, opponent: discord.Member, *args: str
    ) -> None:
        try:
            rating = _parse_challenge_rating(args)
        except DuelCogError:
            discord_common.undo_cooldown(ctx)
            raise
        # A refused tag gives the use back too, as a FilterError.
        tags = cf_common.parse_tags(args, prefix='+')
        bantags = cf_common.parse_tags(args, prefix='~')

        # Also a User, just after leaving: only its id and mention are used.
        challenger = ctx.author
        challenger_id = challenger.id
        challengee_id = opponent.id
        userids = [challenger_id, challengee_id]

        await cf_common.resolve_handles(ctx, self.converter, (challenger, opponent))
        handles: list[str] = []
        for member in (challenger, opponent):
            handle = await self.bot.user_db.get_handle(member.id, ctx.guild.id)
            if handle is None:  # unlinked since
                raise cf_common.HandleNotRegisteredError(member)
            handles.append(handle)

        if not await self.bot.user_db.is_duelist(challenger_id):
            raise DuelCogError(
                f'{ctx.author.mention}, you are not a registered duelist!'
            )
        if not await self.bot.user_db.is_duelist(challengee_id):
            raise DuelCogError(f'{opponent.mention} is not a registered duelist!')
        if challenger_id == challengee_id:
            raise DuelCogError(f'{ctx.author.mention}, you cannot challenge yourself!')
        if await self.bot.user_db.check_duel_challenge(challenger_id):
            raise DuelCogError(f'{ctx.author.mention}, you are currently in a duel!')
        if await self.bot.user_db.check_duel_challenge(challengee_id):
            raise DuelCogError(f'{opponent.mention} is currently in a duel!')
        ended = await self.bot.user_db.last_unaccepted_challenge(
            challenger_id, challengee_id
        )
        if ended is not None and (wait := ended + _RECHALLENGE_WAIT - time.time()) > 0:
            # By name, not mention: the wait is there so they aren't pinged.
            name = markdown.escape(opponent.display_name)
            # Rounded up, to the minute once it is a minute or more.
            shown = math.ceil(wait) if wait < 60 else math.ceil(wait / 60) * 60
            discord_common.undo_cooldown(ctx)  # Codeforces wasn't asked
            raise DuelCogError(
                f'You can challenge {name} again in'
                f' {cf_common.pretty_time_format(shown)}.'
            )

        # Only now, so that a refused challenge asks Codeforces nothing.
        submissions = [await cf.user.status(handle=handle) for handle in handles]
        users = [await self.bot.user_db.fetch_cf_user(handle) for handle in handles]
        lowest_rating = min(user.rating or 0 for user in users)
        suggested_rating = min(
            max(round(lowest_rating, -2) + _DUEL_RATING_DELTA, _MIN_PROBLEM_RATING),
            _MAX_PROBLEM_RATING,
        )
        if rating is None:
            rating = suggested_rating
        unofficial = rating > suggested_rating or tags or bantags
        dtype = DuelType.UNOFFICIAL if unofficial else DuelType.OFFICIAL

        solved = {
            sub.problem.name
            for subs in submissions
            for sub in subs
            if sub.verdict != 'COMPILATION_ERROR'
        }
        seen = {
            name
            for userid in userids
            for (name,) in await self.bot.user_db.get_duel_problem_names(userid)
        }

        def is_candidate(prob: cf.Problem) -> bool:
            return (
                prob.name not in solved
                and prob.name not in seen
                and not any(
                    cf_common.is_contest_writer(prob.contestId, handle)
                    for handle in handles
                )
                and not cf_common.is_nonstandard_problem(prob)
                and prob.matches_all_tags(tags)
                and not prob.matches_any_tag(bantags)
            )

        by_rating: defaultdict[int, list[cf.Problem]] = defaultdict(list)
        for prob in self.bot.cf_cache.problem_cache.problems:
            if prob.rating is not None and prob.rating <= rating:
                by_rating[prob.rating].append(prob)

        # The hardest rating that has a candidate.
        problems: list[cf.Problem] = []
        for _, rated in sorted(by_rating.items(), reverse=True):
            problems = [prob for prob in rated if is_candidate(prob)]
            if problems:
                break

        if not problems:
            raise DuelCogError(
                f'No unsolved {rating} rated problems left for'
                f' {ctx.author.mention} vs {opponent.mention}.'
            )

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0  # not yet scheduled: first
            )
        )

        choice = max(random.randrange(len(problems)) for _ in range(2))
        problem = problems[choice]

        issue_time = time.time()
        try:
            # Judged with these handles, and acted on in this server while the
            # duelists can act here (see complete).
            duelid = await self.bot.user_db.create_duel(
                challenger_id,
                challengee_id,
                issue_time,
                problem,
                dtype,
                guild_id=ctx.guild.id,
                challenger_handle=handles[0],
                challengee_handle=handles[1],
            )
        except DuelistBusyError as busy:
            # Another challenge was made while Codeforces was asked.
            if busy.user_id == challenger_id:
                raise DuelCogError(
                    f'{ctx.author.mention}, you are currently in a duel!'
                ) from busy
            raise DuelCogError(f'{opponent.mention} is currently in a duel!') from busy

        # Timed at once, so that it expires even if the challenge can't be sent.
        expires_at = issue_time + _DUEL_EXPIRY_TIME
        notice = (
            ctx.channel,
            f'{ctx.author.mention}, your request to duel {opponent.mention}'
            ' has expired!',
        )
        self._time_expiry(duelid, expires_at, notice)
        ostr = 'an **unofficial**' if unofficial else 'a'
        view = DuelChallengeView(
            self,
            duelid,
            challenger_id,
            challengee_id,
            problem,
            expires_at=expires_at,
            timeout=_DUEL_EXPIRY_TIME,
        )
        view.message = await ctx.send(
            f'{ctx.author.mention} is challenging'
            f' {opponent.mention} to {ostr} {rating} rated duel!\n\u200b',
            view=view,
        )

    @duel.command(brief='Decline a challenge to a duel')
    async def decline(self, ctx: GuildContext) -> None:
        """Decline the challenge to a duel that you received, in any server.
        The Decline button under the challenge does the same.

        Examples:
            /duel decline
        """
        active = await self.bot.user_db.check_duel_decline(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not being challenged!')
        await self.end_challenge(
            ctx.guild,
            active.id,
            active.challenger,
            ctx.author.id,
            Duel.DECLINED,
            ctx.send,
        )

    @duel.command(brief='Withdraw your challenge to a duel')
    async def withdraw(self, ctx: GuildContext) -> None:
        """Withdraw your challenge to a duel before it is accepted, in any
        server. The Withdraw button under the challenge does the same.

        Examples:
            /duel withdraw
        """
        active = await self.bot.user_db.check_duel_withdraw(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not challenging anyone.')
        await self.end_challenge(
            ctx.guild,
            active.id,
            ctx.author.id,
            active.challengee,
            Duel.WITHDRAWN,
            ctx.send,
        )

    @duel.command(brief='Accept a challenge to a duel')
    async def accept(self, ctx: GuildContext) -> None:
        """Accept the challenge to a duel that you received. The duel and its
        problem start 15 seconds later. The Accept button under the challenge
        does the same. Use it in the server where you were challenged, unless
        you left that server or the bot no longer works there.

        Examples:
            /duel accept
        """
        active = await self.bot.user_db.check_duel_accept(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not being challenged.')
        problem = _duel_problem(
            self.bot, active.problem_name, active.contest_id, active.p_index
        )
        await self.accept_challenge(
            ctx.guild,
            active.id,
            active.challenger,
            ctx.author.id,
            problem,
            active.expires_at if active.expires_at is not None else time.time(),
            ctx.send,
        )

    @duel.command(brief='End your duel once one of you has solved its problem')
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def complete(self, ctx: GuildContext) -> None:
        """End your duel once one of you has solved its problem on Codeforces:
        the first to solve it wins. Only solutions sent once the duel began
        count, from the accounts linked when it was given. Use it in the
        server where the duel was given, unless you left that server or the
        bot no longer works there. An official duel changes both duelists'
        duel ratings.

        Examples:
            /duel complete
        """
        active = await self.bot.user_db.check_duel_complete(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not in a duel.')
        await _refuse_elsewhere(
            self.bot, active.guild_id, ctx.guild, 'Your duel', ctx.author.id
        )

        # Everything that can be missing, before Codeforces is asked or
        # anything is written.
        challenger = await self._duelist(ctx.guild, active.challenger)
        challengee = await self._duelist(ctx.guild, active.challengee)
        # The handles it was given with; for a duel given before they were
        # kept, those linked here, as then.
        challenger_handle = active.challenger_handle or await self._judging_handle(
            challenger
        )
        challengee_handle = active.challengee_handle or await self._judging_handle(
            challengee
        )

        UNSOLVED = 0
        TESTING = -1

        async def get_solve_time(handle: str) -> int:
            # Only what was sent once the duel began. The index is stored in
            # a column of numbers, so it is compared as text.
            _, submissions = await cf_common.submissions_following_renames(handle)
            subs = [
                sub
                for sub in submissions
                if (sub.verdict == 'OK' or sub.verdict == 'TESTING')
                and str(sub.problem.contestId) == str(active.contest_id)
                and str(sub.problem.index) == str(active.p_index)
                and sub.creationTimeSeconds >= active.start_time
            ]

            if not subs:
                return UNSOLVED
            if 'TESTING' in [sub.verdict for sub in subs]:
                return TESTING
            return min(
                subs, key=lambda sub: sub.creationTimeSeconds
            ).creationTimeSeconds

        # Codeforces can take longer to answer than the 3 seconds a slash
        # command has, so the answer is deferred first.
        async with ctx.typing():
            challenger_time = await get_solve_time(challenger_handle)
            challengee_time = await get_solve_time(challengee_handle)

        if challenger_time == TESTING or challengee_time == TESTING:
            await ctx.send(
                f'Wait a bit, {ctx.author.mention}. A submission is still being judged.'
            )
            return

        if challenger_time and challengee_time:
            if challenger_time != challengee_time:
                diff = cf_common.pretty_time_format(
                    abs(challengee_time - challenger_time), always_seconds=True
                )
                first = challenger_time < challengee_time
                winner, loser = (
                    (challenger, challengee) if first else (challengee, challenger)
                )
                win_status = Winner.CHALLENGER if first else Winner.CHALLENGEE
                embed = await self._complete_duel(
                    active.id,
                    win_status,
                    winner,
                    loser,
                    min(challenger_time, challengee_time),
                    1,
                    active.type,
                )
                await ctx.send(
                    f'Both {challenger.mention} and {challengee.mention}'
                    f' solved it but {winner.mention} was {diff} faster!',
                    embed=embed,
                )
            else:
                embed = await self._complete_duel(
                    active.id,
                    Winner.DRAW,
                    challenger,
                    challengee,
                    challenger_time,
                    0.5,
                    active.type,
                )
                await ctx.send(
                    f'{challenger.mention} and {challengee.mention} solved the problem'
                    " in the exact same amount of time! It's a draw!",
                    embed=embed,
                )

        elif challenger_time:
            embed = await self._complete_duel(
                active.id,
                Winner.CHALLENGER,
                challenger,
                challengee,
                challenger_time,
                1,
                active.type,
            )
            await ctx.send(
                f'{challenger.mention} beat {challengee.mention} in a duel!',
                embed=embed,
            )
        elif challengee_time:
            embed = await self._complete_duel(
                active.id,
                Winner.CHALLENGEE,
                challengee,
                challenger,
                challengee_time,
                1,
                active.type,
            )
            await ctx.send(
                f'{challengee.mention} beat {challenger.mention} in a duel!',
                embed=embed,
            )
        else:
            await ctx.send('Nobody solved the problem yet.')

    # The help quotes a constant above, as challenge's does.
    @duel.command(
        brief='Offer a draw, or accept the draw offered to you',
        help=f"""Offer your opponent a draw, or accept the draw they offered. You
        can offer one once the duel has lasted
        {cf_common.pretty_time_format(_DUEL_NO_DRAW_TIME)}. Use it in the server
        where the duel was given, unless you left that server or the bot no
        longer works there.

        Examples:
            /duel draw
        """,
    )
    async def draw(self, ctx: GuildContext) -> None:
        active = await self.bot.user_db.check_duel_draw(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not in a duel.')
        await _refuse_elsewhere(
            self.bot, active.guild_id, ctx.guild, 'Your duel', ctx.author.id
        )

        now = time.time()
        if now - active.start_time < _DUEL_NO_DRAW_TIME:
            draw_time = cf_common.pretty_time_format(
                active.start_time + _DUEL_NO_DRAW_TIME - now
            )
            await ctx.send(
                f'Think more {ctx.author.mention}. You can offer a draw in {draw_time}.'
            )
            return

        opponent_id = (
            active.challengee
            if ctx.author.id == active.challenger
            else active.challenger
        )
        me = await self._duelist(ctx.guild, ctx.author.id)
        opponent = await self._duelist(ctx.guild, opponent_id)
        # The offer is stored, so that a restart keeps it.
        if active.draw_offered_by is None:
            if await self.bot.user_db.offer_draw(active.id, ctx.author.id) == 0:
                raise DuelCogError(
                    'Your opponent offered a draw meanwhile, or the duel ended.'
                    ' Try again.'
                )
            await ctx.send(f'{me.mention} is offering a draw to {opponent.mention}!')
            return

        if active.draw_offered_by == ctx.author.id:
            await ctx.send(f"{ctx.author.mention}, you've already offered a draw.")
            return

        embed = await self._complete_duel(
            active.id, Winner.DRAW, opponent, me, now, 0.5, active.type
        )
        await ctx.send(
            f'{me.mention} accepted draw offer by {opponent.mention}.', embed=embed
        )

    @duel.command(brief="Show a duelist's duel rating and record")
    @app_commands.describe(member='The duelist whose profile to show; you if left out')
    async def profile(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show a duelist's duel rating, their wins, losses and draws, and their
        fastest and slowest wins.

        Examples:
            /duel profile
            /duel profile member:@alice
        """
        assert isinstance(ctx.author, discord.Member)
        member = member or ctx.author
        if not await self.bot.user_db.is_duelist(member.id):
            raise DuelCogError(f'{member.mention} is not a registered duelist.')

        duelist = await self._duelist(ctx.guild, member.id)
        account = (
            None
            if duelist.handle is None
            else await self.bot.user_db.fetch_cf_user(duelist.handle)
        )
        rating = await self.bot.user_db.get_duel_rating(member.id)
        rank = rating2rank(rating)
        rank_title = rank.title if rank else 'Unknown'
        rank_color = rank.color_embed if rank else None
        desc = f'Duelist profile of {rank_title} {member.mention}'
        if duelist.handle is not None:
            desc += f' aka **{duelist.link}**'
        embed = discord.Embed(description=desc, color=rank_color)
        embed.add_field(name='Rating', value=rating, inline=True)

        wins = await self.bot.user_db.get_duel_wins(member.id)
        num_wins = len(wins)
        embed.add_field(name='Wins', value=num_wins, inline=True)
        num_losses = await self.bot.user_db.get_num_duel_losses(member.id)
        embed.add_field(name='Losses', value=num_losses, inline=True)
        num_draws = await self.bot.user_db.get_num_duel_draws(member.id)
        embed.add_field(name='Draws', value=num_draws, inline=True)
        num_declined = await self.bot.user_db.get_num_duel_declined(member.id)
        embed.add_field(name='Declined', value=num_declined, inline=True)
        num_rdeclined = await self.bot.user_db.get_num_duel_rdeclined(member.id)
        embed.add_field(name='Got declined', value=num_rdeclined, inline=True)

        async def duel_to_string(duel: Any) -> str:
            duel_time = cf_common.pretty_time_format(
                duel.finish_time - duel.start_time, shorten=True, always_seconds=True
            )
            when = cf_common.days_ago(duel.start_time)
            loser_id = (
                duel.challenger if member.id != duel.challenger else duel.challengee
            )
            loser = await self._duelist(ctx.guild, loser_id)
            problem = _duel_problem(
                self.bot, duel.problem_name, duel.contest_id, duel.p_index
            )
            return (
                f'{_problem_link(problem, bold=True)}'
                f' versus {loser.link} {when} in {duel_time}'
            )

        if wins:
            # sort by finish_time - start_time
            wins.sort(key=lambda duel: duel.finish_time - duel.start_time)
            embed.add_field(
                name='Fastest win', value=await duel_to_string(wins[0]), inline=False
            )
            embed.add_field(
                name='Slowest win', value=await duel_to_string(wins[-1]), inline=False
            )

        if account is not None:
            embed.set_thumbnail(url=f'{account.titlePhoto}')
        await ctx.send(embed=embed)

    async def _paginate_duels(
        self, data: list[Any], message: str, guild: discord.Guild, show_id: bool
    ) -> list[tuple[str, discord.Embed]]:
        def make_line(entry: Any) -> str:
            duel_time = cf_common.pretty_time_format(
                entry.finish_time - entry.start_time, shorten=True, always_seconds=True
            )
            problem = _duel_problem(
                self.bot, entry.problem_name, entry.contest_id, entry.p_index
            )
            when = cf_common.days_ago(entry.start_time)
            idstr = f'{entry.id}: ' if show_id else ''
            challenger = users[entry.challenger]
            challengee = users[entry.challengee]
            if entry.winner != Winner.DRAW:
                won = entry.winner == Winner.CHALLENGER
                winner, loser = (
                    (challenger, challengee) if won else (challengee, challenger)
                )
                return (
                    f'{idstr}{_problem_link(problem)} won by {winner.link}'
                    f' vs {loser.link} {when} in {duel_time}'
                )
            return (
                f'{idstr}{_problem_link(problem)} drawn by {challenger.link} and'
                f' {challengee.link} {when} after {duel_time}'
            )

        def make_page(chunk: Sequence[Any]) -> tuple[str, discord.Embed]:
            log_str = '\n'.join(make_line(entry) for entry in chunk)
            embed = discord_common.cf_color_embed(description=log_str)
            return message, embed

        if not data:
            raise DuelCogError('There are no duels to show.')

        # Each duelist once, however many lines they are on.
        users = await self._duelists(
            guild,
            (
                user_id
                for entry in data
                for user_id in (entry.challenger, entry.challengee)
            ),
        )
        return [make_page(chunk) for chunk in paginator.chunkify(data, 7)]

    @duel.command(brief='Show the duels between two members', aliases=['versushistory'])
    @app_commands.describe(
        member1='One of the two members; name at least this one',
        member2='The other member; you if left out',
    )
    async def vshistory(
        self,
        ctx: GuildContext,
        member1: discord.Member | None = None,
        member2: discord.Member | None = None,
    ) -> None:
        """Show the duels finished between two members, and how many each won.
        Name one member to see their duels with you.

        Examples:
            /duel vshistory member1:@alice
            /duel vshistory member1:@alice member2:@bob
        """
        if not member1:
            raise DuelCogError(
                'Name a member to see your duels with them, or two members.'
            )

        assert isinstance(ctx.author, discord.Member)
        member2 = member2 or ctx.author
        data = await self.bot.user_db.get_pair_duels(member1.id, member2.id)
        wins, losses, draws = 0, 0, 0
        for duel in data:
            if duel.winner != Winner.DRAW:
                winnerid = (
                    duel.challenger
                    if duel.winner == Winner.CHALLENGER
                    else duel.challengee
                )
                if winnerid == member1.id:
                    wins += 1
                else:
                    losses += 1
            else:
                draws += 1
        message = (
            f'{markdown.code(member1.display_name)} ({wins}/{draws}/{losses})'
            f' {markdown.code(member2.display_name)}'
        )
        pages = await self._paginate_duels(data, message, ctx.guild, False)
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @duel.command(brief="Show a member's finished duels")
    @app_commands.describe(member='The member whose duels to show; you if left out')
    async def history(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show a member's finished duels, the newest first.

        Examples:
            /duel history
            /duel history member:@alice
        """
        assert isinstance(ctx.author, discord.Member)
        member = member or ctx.author
        data = await self.bot.user_db.get_duels(member.id)
        message = f'Finished duels of {markdown.code(member.display_name)}'
        pages = await self._paginate_duels(data, message, ctx.guild, False)
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    async def _recent_duels(self, guild: discord.Guild) -> list[Any]:
        """The latest finished duels between members of ``guild``, at most
        _RECENT_DUELS of them, the newest first, as the duels table orders
        them: by start time.

        Each member's duels are read, rather than the latest duels of every
        server, so that other servers' duels can't crowd this server's out.
        """
        found: dict[int, Any] = {}
        for user_id, _rating in await self.bot.user_db.get_duelists():
            if guild.get_member(user_id) is None:
                continue
            for entry in await self.bot.user_db.get_duels(user_id):
                if _are_members(guild, entry.challenger, entry.challengee):
                    found[entry.id] = entry
        newest = sorted(
            found.values(),
            key=lambda entry: (entry.start_time, entry.id),
            reverse=True,
        )
        return newest[:_RECENT_DUELS]

    @duel.command(brief="Show this server's most recent duels")
    async def recent(self, ctx: GuildContext) -> None:
        """Show the latest finished duels between members of this server.

        Examples:
            /duel recent
        """
        data = await self._recent_duels(ctx.guild)
        pages = await self._paginate_duels(
            data, 'Recent duels in this server', ctx.guild, True
        )
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @duel.command(brief='Show the duels going on in this server')
    @app_commands.describe(
        member='The member whose duel to show; every duel in this server if left out'
    )
    async def ongoing(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show the duels going on between members of this server, or only a
        given member's duel.

        Examples:
            /duel ongoing
            /duel ongoing member:@alice
        """

        def make_line(entry: Any) -> str:
            problem = _duel_problem(
                self.bot, entry.problem_name, entry.contest_id, entry.p_index
            )
            when = cf_common.pretty_time_format(
                time.time() - entry.start_time, shorten=True, always_seconds=True
            )
            challenger = users[entry.challenger]
            challengee = users[entry.challengee]
            return (
                f'{challenger.link} vs {challengee.link}:'
                f' {_problem_link(problem)} {when}'
            )

        def make_page(chunk: Sequence[Any]) -> tuple[str, discord.Embed]:
            message = 'Ongoing duels in this server'
            lines = [make_line(entry) for entry in chunk]
            log_str = '\n'.join(lines)
            embed = discord_common.cf_color_embed(description=log_str)
            return message, embed

        def shown(entry: Any) -> bool:
            if not _are_members(ctx.guild, entry.challenger, entry.challengee):
                return False
            return member is None or member.id in (entry.challenger, entry.challengee)

        duels = await self.bot.user_db.get_ongoing_duels()
        data = [entry for entry in duels if shown(entry)]
        if not data:
            if member is not None:
                raise DuelCogError(
                    f'{member.mention} has no ongoing duel in this server.'
                )
            raise DuelCogError('There are no ongoing duels in this server.')

        users = await self._duelists(
            ctx.guild,
            (
                user_id
                for entry in data
                for user_id in (entry.challenger, entry.challengee)
            ),
        )
        pages = [make_page(chunk) for chunk in paginator.chunkify(data, 7)]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @duel.command(brief="Rank this server's duelists by duel rating")
    async def ranklist(self, ctx: GuildContext) -> None:
        """Rank this server's duelists by duel rating. Only those who have
        finished a duel are listed.

        Examples:
            /duel ranklist
        """
        ranked = await self.bot.user_db.get_ranked_duelists(ctx.guild.id)
        users = [
            (member, handle, rating)
            for user_id, rating, handle in ranked
            if (member := ctx.guild.get_member(user_id)) is not None
        ]

        _PER_PAGE = 10

        def make_page(chunk: Sequence[Any], page_num: int) -> tuple[str, discord.Embed]:
            style = table.Style('{:>}  {:<}  {:<}  {:<}')
            t = table.Table(style)
            t += table.Header('#', 'Name', 'Handle', 'Rating')
            t += table.Line()
            for index, (member, handle, rating) in enumerate(chunk):
                duel_rank = rating2rank(rating)
                rating_str = f'{rating} ({duel_rank.title_abbr if duel_rank else "?"})'
                t += table.Data(
                    _PER_PAGE * page_num + index,
                    member.display_name,
                    handle if handle is not None else '-',
                    rating_str,
                )

            table_str = markdown.code_block(str(t))
            embed = discord_common.cf_color_embed(description=table_str)
            return 'List of duelists', embed

        if not users:
            raise DuelCogError('There are no active duelists.')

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

    async def _invalidate_duel(
        self, ctx: GuildContext, duel: Any, *, linked_here: bool
    ) -> None:
        """Invalidate an ongoing duel. With ``linked_here``, as a moderator does
        outside the server the duel was given in, only one whose duelists both
        linked a handle in this server.
        """
        challenger = await self._duelist(ctx.guild, duel.challenger)
        challengee = await self._duelist(ctx.guild, duel.challengee)
        if linked_here:
            for duelist in (challenger, challengee):
                if duelist.handle is None:
                    raise DuelCogError(
                        f'{duelist.mention} has no Codeforces handle linked in this'
                        " server, so their duel can't be invalidated here."
                    )
        if await self.bot.user_db.invalidate_duel(duel.id) == 0:
            raise DuelCogError(f'Unable to invalidate duel {duel.id}.')
        await ctx.send(
            f'Duel between {challenger.mention} and'
            f' {challengee.mention} has been invalidated.'
        )

    # The help quotes a constant above, as challenge's does.
    @duel.command(
        brief='Invalidate your duel if you had solved its problem before it began',
        help=f"""Invalidate your duel if you had solved its problem before the
        duel began. An invalid duel has no winner and changes no ratings. You
        can invalidate a duel only in its first
        {cf_common.pretty_time_format(_DUEL_INVALIDATE_TIME)}. Use it in the
        server where the duel was given, unless you left that server or the bot
        no longer works there.

        Examples:
            /duel invalidate
        """,
    )
    async def invalidate(self, ctx: GuildContext) -> None:
        active = await self.bot.user_db.check_duel_complete(ctx.author.id)
        if not active:
            raise DuelCogError(f'{ctx.author.mention}, you are not in a duel.')
        await _refuse_elsewhere(
            self.bot, active.guild_id, ctx.guild, 'Your duel', ctx.author.id
        )

        if time.time() - active.start_time > _DUEL_INVALIDATE_TIME:
            window = cf_common.pretty_time_format(_DUEL_INVALIDATE_TIME)
            raise DuelCogError(
                f'{ctx.author.mention}, you can invalidate a duel only in its'
                f' first {window}.'
            )
        await self._invalidate_duel(ctx, active, linked_here=False)

    @duel.command(brief="Invalidate a member's ongoing duel")
    @app_commands.describe(member='A member in the duel to invalidate')
    async def _invalidate(self, ctx: GuildContext, member: discord.Member) -> None:
        """Invalidate a member's ongoing duel: it ends with no winner and
        changes no ratings. Only in the server where it was given, while the
        member is a member of it and the bot works there; otherwise, as for a
        duel from before servers were kept, in any server where both duelists
        linked a handle.

        Examples:
            ;duel _invalidate @alice
        """
        active = await self.bot.user_db.check_duel_complete(member.id)
        if not active:
            raise DuelCogError(f'{member.mention} is not in a duel.')
        await _refuse_elsewhere(
            self.bot,
            active.guild_id,
            ctx.guild,
            f"{member.mention}'s duel",
            member.id,
        )

        await self._invalidate_duel(
            ctx, active, linked_here=active.guild_id != ctx.guild.id
        )

    # Plotting is slow, so it has a cooldown, which a mistyped member doesn't
    # spend.
    @duel.command(
        brief='Plot the duel ratings of up to 5 members',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def rating(self, ctx: GuildContext, *members: discord.Member) -> None:
        """Plot how the duel ratings of up to 5 members changed over their
        official duels; yours if you name nobody.

        Examples:
            ;duel rating
            ;duel rating @alice @bob
        """
        assert isinstance(ctx.author, discord.Member)
        members = members or (ctx.author,)
        if len(members) > 5:
            raise DuelCogError('Cannot plot more than 5 duelists at once.')

        duelists = [member.id for member in members]
        duels = await self.bot.user_db.get_complete_official_duels()
        rating: dict[int, int] = {}
        plot_data = defaultdict(list)
        time_tick = 0
        for challenger, challengee, winner, _finish_time in duels:
            challenger_r = rating.get(challenger, 1500)
            challengee_r = rating.get(challengee, 1500)
            if winner == Winner.CHALLENGER:
                delta = round(elo_delta(challenger_r, challengee_r, 1))
            elif winner == Winner.CHALLENGEE:
                delta = round(elo_delta(challenger_r, challengee_r, 0))
            else:
                delta = round(elo_delta(challenger_r, challengee_r, 0.5))

            rating[challenger] = challenger_r + delta
            rating[challengee] = challengee_r - delta
            if challenger in duelists or challengee in duelists:
                if challenger in duelists:
                    plot_data[challenger].append((time_tick, rating[challenger]))
                if challengee in duelists:
                    plot_data[challengee].append((time_tick, rating[challengee]))
                time_tick += 1

        if time_tick == 0:
            raise DuelCogError('Nothing to plot.')

        # plot at least from mid gray to mid purple
        min_rating = 1350
        max_rating = 1550
        for rating_data in plot_data.values():
            for _tick, r in rating_data:
                min_rating = min(min_rating, r)
                max_rating = max(max_rating, r)

        names = {member.id: member.display_name for member in members}
        labels: list[Any] = [
            gc.StrWrap(f'{names[duelist]} ({rating_data[-1][1]})')
            for duelist, rating_data in plot_data.items()
        ]

        def draw(fig: Figure, ax: Axes) -> None:
            for rating_data in plot_data.values():
                x, y = zip(*rating_data, strict=False)
                ax.plot(
                    x,
                    y,
                    linestyle='-',
                    marker='o',
                    markersize=2,
                    markerfacecolor='white',
                    markeredgewidth=0.5,
                )

            gc.plot_rating_bg(ax, cast(Sequence[cf.Rank], DUEL_RANKS))
            ax.set_xlim(0, time_tick - 1)
            ax.set_ylim(min_rating - 100, max_rating + 100)
            ax.legend(labels, loc='upper left', prop=gc.fontprop)

        embed = discord_common.cf_color_embed(title='Duel rating graph')
        await gc.send_plot(ctx, draw, embed)

    @discord_common.send_error_if(
        DuelCogError, cf_common.ResolveHandleError, cf_common.FilterError
    )
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Dueling(bot))
