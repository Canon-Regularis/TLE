import datetime
import random
from collections import defaultdict
from collections.abc import Sequence
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    hybrid,
    markdown,
    paginator,
)
from tle.util.cache import ContestNotFound
from tle.util.context import GuildContext
from tle.util.db.user_db_conn import (
    ActiveChallenge,
    Gitgud,
    GitlogEntry,
    MemberAccount,
)

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

_GITGUD_NO_SKIP_TIME = 3 * 60 * 60
_GITGUD_SCORE_DISTRIB = (2, 3, 5, 8, 12, 17, 23)
_GITGUD_MAX_ABS_DELTA_VALUE = 300
# The most times teamrate counts one player: far more would overflow a float.
_TEAMRATE_MAX_COUNT = 1000
# The most characters Discord allows in an embed's title.
_EMBED_TITLE_LIMIT = 256


class CodeforcesCogError(commands.CommandError):
    pass


# The gitgud commands and gimme run one at a time for each member (see
# cf_common.user_guard); one used while another is running gets this reply.
GITGUD_RUNNING_MESSAGE = (
    'You already have a gitgud command running. Try again when it finishes.'
)


def _gitgud_running() -> CodeforcesCogError:
    """The error for a gitgud command used while another one of the member's
    is still running.
    """
    return CodeforcesCogError(GITGUD_RUNNING_MESSAGE)


def _solves(sub: cf.Submission, challenge: ActiveChallenge) -> bool:
    """Whether ``sub`` solves ``challenge``: accepted, for its problem in its
    contest, and sent once it was given.
    """
    return (
        sub.verdict == 'OK'
        and sub.problem.contestId == challenge.contest_id
        and sub.problem.index == challenge.p_index
        and sub.creationTimeSeconds >= challenge.issue_time
    )


class Codeforces(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot = bot
        self.converter = commands.MemberConverter()

    async def _validate_gitgud_status(
        self, ctx: GuildContext, delta: int | None
    ) -> None:
        # Codeforces hasn't been asked anything yet, so a refusal here gives
        # back the use that the command's cooldown counted.
        if delta is not None and delta % 100 != 0:
            discord_common.undo_cooldown(ctx)
            raise CodeforcesCogError('Delta must be a multiple of 100.')

        if delta is not None and abs(delta) > _GITGUD_MAX_ABS_DELTA_VALUE:
            discord_common.undo_cooldown(ctx)
            raise CodeforcesCogError(
                f'Delta must range from -{_GITGUD_MAX_ABS_DELTA_VALUE}'
                f' to {_GITGUD_MAX_ABS_DELTA_VALUE}.'
            )

        user_id = ctx.message.author.id
        active = await self.bot.user_db.gitgud.check_challenge(user_id)
        if active is not None:
            url = f'{cf.CONTEST_BASE_URL}{active.contest_id}/problem/{active.p_index}'
            discord_common.undo_cooldown(ctx)
            raise CodeforcesCogError(
                f'You have an active challenge {markdown.escape(active.problem_name)}'
                f' at {url}'
            )

    async def _gitgud(
        self, ctx: GuildContext, handle: str, problem: cf.Problem, delta: int
    ) -> None:
        # The caller of this function is responsible for calling
        # `_validate_gitgud_status` first.
        user_id = ctx.author.id

        issue_time = datetime.datetime.now().timestamp()
        # Judged with this handle, and claimed in this server while the member
        # can act here (see gotgud).
        rc = await self.bot.user_db.gitgud.new_challenge(
            user_id, issue_time, problem, delta, guild_id=ctx.guild.id, handle=handle
        )
        if rc != 1:
            raise CodeforcesCogError(
                'Your challenge has already been added to the database!'
            )

        title = markdown.escape(f'{problem.index}. {problem.name}')
        contest = self.bot.cf_cache.contest_cache.get_contest(problem.contestId)
        desc = markdown.escape(contest.name)
        embed = discord.Embed(title=title, url=problem.url, description=desc)
        embed.add_field(name='Rating', value=problem.rating)
        await ctx.send(f'Challenge problem for {markdown.code(handle)}', embed=embed)

    # The cooldowns of the commands below count a use only once the command's
    # arguments are parsed, so that a mistyped command costs no wait.
    @hybrid.command(
        brief='Upsolve a problem from a contest you took part in, for gitgud points',
        cooldown_after_parsing=True,
    )
    @app_commands.describe(
        choice="A problem's number in the list, to take it as your gitgud challenge; "
        'shows the list if left out'
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def upsolve(self, ctx: GuildContext, choice: int | None = None) -> None:
        """Upsolve a problem from a rated contest you took part in, for gitgud points.

        Without a number, it lists the newest problems you haven't solved from
        those contests, rated within 300 of your rating. With a problem's number,
        that problem becomes your gitgud challenge, and its points depend on its
        rating minus yours:

        delta  | -300 | -200 | -100 |  0  | +100 | +200 | +300
        points |   2  |   3  |   5  |  8  |  12  |  17  |  23

        Examples:
            /upsolve
            /upsolve choice:2
            ;upsolve 2
        """
        await self._validate_gitgud_status(ctx, delta=None)
        (handle,) = await cf_common.resolve_handles(ctx, self.converter, (ctx.author,))
        # Codeforces may take longer than the 3 seconds a slash command has to
        # answer, so typing defers the answer first.
        async with ctx.typing():
            user = await cf_common.linked_account(self.bot.user_db, handle)
            resp = await cf.user.rating(handle=handle)
            submissions = await cf.user.status(handle=handle)
        rating = round(user.effective_rating, -2)
        contests = {change.contestId for change in resp}
        solved = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}
        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.name not in solved
            and prob.contestId in contests
            and prob.rating is not None  # as every cached problem is
            and abs(rating - prob.rating) <= 300
        ]

        if not problems:
            raise CodeforcesCogError('Problems not found within the search parameters')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0  # not yet scheduled: last
            ),
            reverse=True,
        )

        if choice is not None and 0 < choice <= len(problems):
            problem = problems[choice - 1]
            assert problem.rating is not None  # kept above only if rated
            await self._gitgud(ctx, handle, problem, problem.rating - rating)
        else:
            msg = '\n'.join(
                f'{i + 1}: {markdown.link(prob.name, prob.url)} [{prob.rating}]'
                for i, prob in enumerate(problems[:5])
            )
            title = f'Select a problem to upsolve (1-{len(problems)}):'
            embed = discord_common.cf_color_embed(title=title, description=msg)
            await ctx.send(embed=embed)

    @commands.command(
        brief="Get a random Codeforces problem you haven't solved, by rating and tags",
        usage='[rating] [+tag...] [~tag...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def gimme(self, ctx: GuildContext, *args: str) -> None:
        """Get a random Codeforces problem you haven't solved, at your rating.

        Add a rating, a multiple of 100 from 800 to 3500 such as 1800, for a
        problem of that rating instead. Add tags with `+` to ask for them, or
        with `~` to rule them out: part of a tag's name is enough, such as
        `+binary` for binary search.

        Examples:
            ;gimme
            ;gimme 1800
            ;gimme +dp ~math 1600
        """
        (handle,) = await cf_common.resolve_handles(ctx, self.converter, (ctx.author,))
        cf_user = await cf_common.linked_account(self.bot.user_db, handle)
        rating: int | None = round(cf_user.effective_rating, -2)
        tags = cf_common.parse_tags(args, prefix='+')
        bantags = cf_common.parse_tags(args, prefix='~')
        rating = cf_common.parse_rating(args, rating)

        submissions = await cf.user.status(handle=handle)
        solved = {sub.problem.name for sub in submissions if sub.verdict == 'OK'}

        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.rating == rating
            and prob.name not in solved
            and not cf_common.is_contest_writer(prob.contestId, handle)
            and prob.matches_all_tags(tags)
            and not prob.matches_any_tag(bantags)
        ]

        if not problems:
            raise CodeforcesCogError('Problems not found within the search parameters')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0  # not yet scheduled: first
            )
        )

        choice = max([random.randrange(len(problems)) for _ in range(2)])
        problem = problems[choice]

        title = markdown.escape(f'{problem.index}. {problem.name}')
        contest = self.bot.cf_cache.contest_cache.get_contest(problem.contestId)
        desc = markdown.escape(contest.name)
        embed = discord.Embed(title=title, url=problem.url, description=desc)
        embed.add_field(name='Rating', value=problem.rating)
        if tags:
            # Each of the problem's tags once, however many typed tags match it.
            matched = dict.fromkeys(problem.get_matched_tags(tags))
            tagslist = markdown.escape(', '.join(matched))
            embed.add_field(name='Matched tags', value=tagslist)
        await ctx.send(f'Recommended problem for {markdown.code(handle)}', embed=embed)

    @commands.command(
        brief='List the problems you or other Codeforces users solved, newest first',
        usage='[handles...] [+hardest] [filters...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def stalk(self, ctx: GuildContext, *args: str) -> None:
        """List the problems you or other Codeforces users solved, newest first.

        Give up to 5 Codeforces handles, or members' names after `!`; without
        any, it lists yours. Add `+hardest` to list the highest-rated first, and
        any of these filters:
        - `+contest`, `+virtual`, `+practice`: solved that way only
        - `+outof`: solved out of competition only
        - `+team`: count team solutions too
        - `+dp`, `~math`: with that tag, or without it
        - `r>=1500`, `r<=2000`: rated at least, or at most, that
        - `d>=2024`, `d<01062025`: solved from, or before, that date
        - `c+edu`: from contests whose names contain that text
        - `i+A`: with that problem index

        Dates are yyyy, mmyyyy or ddmmyyyy.

        Examples:
            ;stalk
            ;stalk tourist +hardest
            ;stalk +dp r>=1800 d>=2024
        """
        (hardest,), remaining = cf_common.filter_flags(args, ['+hardest'])
        filt = cf_common.SubFilter(False)
        filtered_args = filt.parse(remaining)
        handles = await cf_common.resolve_handles(
            ctx, self.converter, filtered_args or (ctx.author,)
        )
        all_subs = [await cf.user.status(handle=handle) for handle in handles]
        submissions = [sub for subs in all_subs for sub in subs]
        submissions = filt.filter_subs(submissions)

        if not submissions:
            raise CodeforcesCogError(
                'Submissions not found within the search parameters'
            )

        if hardest:
            submissions.sort(
                key=lambda sub: (sub.problem.rating or 0, sub.creationTimeSeconds),
                reverse=True,
            )
        else:
            submissions.sort(key=lambda sub: sub.creationTimeSeconds, reverse=True)

        def make_line(sub: cf.Submission) -> str:
            data = (
                markdown.link(sub.problem.name, sub.problem.url),
                f'[{sub.problem.rating if sub.problem.rating else "?"}]',
                f'({cf_common.days_ago(sub.creationTimeSeconds)})',
            )
            return '\N{EN SPACE}'.join(data)

        def make_page(chunk: Sequence[cf.Submission]) -> tuple[str, discord.Embed]:
            title = '{} solved problems by {}'.format(
                'Hardest' if hardest else 'Recently',
                ', '.join(markdown.code(handle) for handle in handles),
            )
            hist_str = '\n'.join(make_line(sub) for sub in chunk)
            embed = discord_common.cf_color_embed(description=hist_str)
            return title, embed

        pages = [
            make_page(chunk) for chunk in paginator.chunkify(submissions[:100], 10)
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='Pick four problems that none of you has tried, for a mashup contest',
        usage='[handles...] [+tag...] [~tag...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def mashup(self, ctx: GuildContext, *args: str) -> None:
        """Pick four problems that none of you has tried, for a mashup contest.

        Give up to 5 Codeforces handles, or members' names after `!`; without
        any, it picks for you. The problems are rated within 100 of your average
        rating. Add tags with `+` to ask for them, or with `~` to rule them out.

        Examples:
            ;mashup
            ;mashup tourist !alice +greedy ~math
        """
        names = [arg for arg in args if arg and not arg.startswith(('+', '~'))]
        tags = cf_common.parse_tags(args, prefix='+')
        bantags = cf_common.parse_tags(args, prefix='~')

        handles = await cf_common.resolve_handles(
            ctx, self.converter, names or (ctx.author,)
        )
        resp = [await cf.user.status(handle=handle) for handle in handles]
        submissions = [sub for user in resp for sub in user]
        solved = {sub.problem.name for sub in submissions}
        info = await cf.user.info(handles=handles)
        rating = int(
            round(sum(user.effective_rating for user in info) / len(handles), -2)
        )
        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if prob.rating is not None
            and abs(prob.rating - rating) <= 100
            and prob.name not in solved
            and not any(
                cf_common.is_contest_writer(prob.contestId, handle)
                for handle in handles
            )
            and not cf_common.is_nonstandard_problem(prob)
            and prob.matches_all_tags(tags)
            and not prob.matches_any_tag(bantags)
        ]

        if len(problems) < 4:
            raise CodeforcesCogError('Problems not found within the search parameters')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0  # not yet scheduled: first
            )
        )

        choices: list[int] = []
        for i in range(4):
            k = max(random.randrange(len(problems) - i) for _ in range(2))
            for c in choices:
                if k >= c:
                    k += 1
            choices.append(k)
            choices.sort()

        problems = list(reversed([problems[k] for k in choices]))
        msg = '\n'.join(
            f'{"ABCD"[i]}: {markdown.link(p.name, p.url)} [{p.rating}]'
            for i, p in enumerate(problems)
        )
        str_handles = ', '.join(markdown.code(handle) for handle in handles)
        embed = discord_common.cf_color_embed(description=msg)
        await ctx.send(f'Mashup contest for {str_handles}', embed=embed)

    @hybrid.command(
        brief='Get a problem to solve for gitgud points', cooldown_after_parsing=True
    )
    @app_commands.describe(
        delta="The problem's rating minus yours, from -300 to 300 in steps of 100; "
        '0 if left out'
    )
    @commands.cooldown(1, 10, commands.BucketType.user)
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def gitgud(self, ctx: GuildContext, delta: int = 0) -> None:
        """Get a problem to solve for gitgud points.

        It is one you haven't tried, rated your rating plus delta, and is worth
        the points below. Claim them with gotgud once you have solved it, or skip
        it with nogud, in the server where you got it. Only a solve sent after
        you got it counts, and only of that problem: not its copy in another
        contest, such as the other division's. You can have one challenge at a
        time.

        delta  | -300 | -200 | -100 |  0  | +100 | +200 | +300
        points |   2  |   3  |   5  |  8  |  12  |  17  |  23

        Examples:
            /gitgud
            /gitgud delta:200
            ;gitgud -100
        """
        await self._validate_gitgud_status(ctx, delta)
        (handle,) = await cf_common.resolve_handles(ctx, self.converter, (ctx.author,))
        # Codeforces may take longer than the 3 seconds a slash command has to
        # answer, so typing defers the answer first.
        async with ctx.typing():
            user = await cf_common.linked_account(self.bot.user_db, handle)
            submissions = await cf.user.status(handle=handle)
        rating = round(user.effective_rating, -2)
        solved = {sub.problem.name for sub in submissions}
        noguds = await self.bot.user_db.gitgud.get_noguds(ctx.message.author.id)

        problems = [
            prob
            for prob in self.bot.cf_cache.problem_cache.problems
            if (
                prob.rating == rating + delta
                and prob.name not in solved
                and prob.name not in noguds
            )
        ]

        def check(problem: cf.Problem) -> bool:
            return not cf_common.is_nonstandard_problem(problem) and (
                problem.contestId is None
                or not cf_common.is_contest_writer(problem.contestId, handle)
            )

        problems = list(filter(check, problems))
        if not problems:
            raise CodeforcesCogError('No problem to assign')

        problems.sort(
            key=lambda problem: (
                self.bot.cf_cache.contest_cache.get_contest(
                    problem.contestId
                ).startTimeSeconds
                or 0  # not yet scheduled: first
            )
        )

        choice = max(random.randrange(len(problems)) for _ in range(2))
        await self._gitgud(ctx, handle, problems[choice], delta)

    @hybrid.command(brief="Show your gitgud history, or another member's")
    @app_commands.describe(
        member='The member whose gitgud history to show; you if left out'
    )
    async def gitlog(
        self, ctx: GuildContext, member: discord.Member | None = None
    ) -> None:
        """Show your gitgud history, or another member's, newest first.

        Each problem shows its rating and, once solved, when and for how many
        points. Challenges that staff skipped are left out.

        Examples:
            /gitlog
            /gitlog member:@alice
            ;gitlog @alice
        """

        assert isinstance(ctx.author, discord.Member)
        shown = member or ctx.author

        def make_line(entry: GitlogEntry) -> str:
            issue, finish, name, contest, index, delta, status = entry
            problem = self.bot.cf_cache.problem_cache.find(name, contest, index)
            if problem is None:
                # Gone from the cache: what the challenge stored, unrated.
                problem = cf.Problem(
                    contest, None, index, name, 'PROGRAMMING', None, None, []
                )
            rating = '?' if problem.rating is None else problem.rating
            line = f'{markdown.link(name, problem.url)}\N{EN SPACE}[{rating}]'
            if finish:
                time_str = cf_common.days_ago(finish)
                points = f'{_GITGUD_SCORE_DISTRIB[delta // 100 + 3]:+}'
                line += f'\N{EN SPACE}{time_str}\N{EN SPACE}[{points}]'
            return line

        def make_page(chunk: Sequence[GitlogEntry]) -> tuple[str, discord.Embed]:
            message = f'gitgud log for {markdown.escape(shown.display_name)}'
            log_str = '\n'.join(make_line(entry) for entry in chunk)
            embed = discord_common.cf_color_embed(description=log_str)
            return message, embed

        data = await self.bot.user_db.gitgud.gitlog(shown.id)
        if not data:
            raise CodeforcesCogError(f'{shown.mention} has no gitgud history.')

        pages = [make_page(chunk) for chunk in paginator.chunkify(data, 7)]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @hybrid.command(
        brief='Claim the points for your gitgud challenge once you have solved it'
    )
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def gotgud(self, ctx: GuildContext) -> None:
        """Claim the points for your gitgud challenge once you have solved it.

        It counts as solved once Codeforces has accepted a solution of yours,
        sent after you got the challenge, from the account you had linked
        then. Only that problem counts: not the same problem in another
        contest, such as the other division's. Claim it in the server where
        you got it, unless you left that server or the bot no longer works
        there.

        Examples:
            /gotgud
            ;gotgud
        """
        user_id = ctx.message.author.id
        active = await self.bot.user_db.gitgud.check_challenge(user_id)
        if not active:
            raise CodeforcesCogError('You do not have an active challenge')
        refusal = await discord_common.elsewhere_refusal(
            self.bot,
            active.guild_id,
            ctx.guild.id,
            'Your gitgud challenge',
            user_id=user_id,
        )
        if refusal is not None:
            raise CodeforcesCogError(refusal)
        if active.handle is not None:
            handle = active.handle
        else:
            # Given before handles were kept: the one linked here, as then.
            (handle,) = await cf_common.resolve_handles(
                ctx, self.converter, (ctx.author,)
            )

        # Codeforces may take longer than the 3 seconds a slash command has to
        # answer, so typing defers the answer first.
        async with ctx.typing():
            handle, submissions = await cf_common.submissions_following_renames(handle)
        if not any(_solves(sub, active) for sub in submissions):
            raise CodeforcesCogError("You haven't completed your challenge.")

        challenge_id, issue_time = active.id, active.issue_time
        delta = _GITGUD_SCORE_DISTRIB[active.rating_delta // 100 + 3]
        finish_time = int(datetime.datetime.now().timestamp())
        rc = await self.bot.user_db.gitgud.complete_challenge(
            user_id, challenge_id, finish_time, delta
        )
        if rc == 1:
            duration = cf_common.pretty_time_format(finish_time - issue_time)
            await ctx.send(
                f'Challenge completed in {duration}. {markdown.escape(handle)} gained '
                f'{delta} points.'
            )
        else:
            await ctx.send('You have already claimed your points')

    @hybrid.command(brief='Skip your gitgud challenge, without points')
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def nogud(self, ctx: GuildContext) -> None:
        """Skip your gitgud challenge, without points.

        You can skip it once 3 hours have passed since you got it, and gitgud
        won't give you that problem again. Skip it in the server where you got
        it, unless you left that server or the bot no longer works there.

        Examples:
            /nogud
            ;nogud
        """
        user_id = ctx.message.author.id
        active = await self.bot.user_db.gitgud.check_challenge(user_id)
        if not active:
            raise CodeforcesCogError('You do not have an active challenge')
        refusal = await discord_common.elsewhere_refusal(
            self.bot,
            active.guild_id,
            ctx.guild.id,
            'Your gitgud challenge',
            user_id=user_id,
        )
        if refusal is not None:
            raise CodeforcesCogError(refusal)

        challenge_id, issue_time = active.id, active.issue_time
        finish_time = int(datetime.datetime.now().timestamp())
        if finish_time - issue_time < _GITGUD_NO_SKIP_TIME:
            skip_time = cf_common.pretty_time_format(
                issue_time + _GITGUD_NO_SKIP_TIME - finish_time
            )
            await ctx.send(f'Think more. You can skip your challenge in {skip_time}.')
            return
        await self.bot.user_db.gitgud.skip_challenge(
            user_id, challenge_id, Gitgud.NOGUD
        )
        await ctx.send('Challenge skipped.')

    @hybrid.command(brief="Skip a member's gitgud challenge for them")
    @app_commands.describe(member='The member whose gitgud challenge to skip')
    @cf_common.user_guard(group='gitgud', get_exception=_gitgud_running)
    async def _nogud(self, ctx: GuildContext, member: discord.Member) -> None:
        """Skip a member's gitgud challenge for them, at once and without points.

        The challenge leaves their gitgud history, and gitgud may give them the
        problem again. Only in the server where they got it, while they are a
        member of it and the bot works there; otherwise, as for a challenge
        from before servers were kept, in any server where they linked a
        handle.

        Examples:
            /_nogud member:@alice
            ;_nogud @alice
        """
        active = await self.bot.user_db.gitgud.check_challenge(member.id)
        if active is None:
            raise CodeforcesCogError(
                f'{member.mention} has no gitgud challenge to skip.'
            )
        refusal = await discord_common.elsewhere_refusal(
            self.bot,
            active.guild_id,
            ctx.guild.id,
            f"{member.mention}'s challenge",
            user_id=member.id,
        )
        if refusal is not None:
            raise CodeforcesCogError(refusal)
        if active.guild_id != ctx.guild.id and (
            await self.bot.user_db.handles.get_handle(member.id, ctx.guild.id) is None
        ):
            # Not given here: only staff of a server where they linked a
            # handle may skip it.
            raise CodeforcesCogError(
                f'{member.mention} has no Codeforces handle linked in this server,'
                " so their challenge can't be skipped here."
            )
        rc = await self.bot.user_db.gitgud.skip_challenge(
            member.id, active.id, Gitgud.FORCED_NOGUD
        )
        if rc == 1:
            await ctx.send('Challenge skip forced.')
        else:
            await ctx.send('Failed to force challenge skip.')

    @commands.command(
        brief='Suggest past contests that none of you has tried, for a virtual contest',
        usage='[handles...] [+text...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    # One at a time in a server: each asks Codeforces about up to 25 handles.
    @discord_common.once_at_a_time_in_server()
    async def vc(self, ctx: GuildContext, *args: str) -> None:
        """Suggest past contests that none of you has tried, for a virtual contest.

        Give up to 25 Codeforces handles, or members' names after `!`; without
        any, it suggests contests for you. They suit your average rating: Div. 3
        below 1600, Div. 2 below 2100, and Div. 1, Global and similar rounds from
        2100. Add `+text` for contests whose names contain that text instead, such
        as `+edu`.

        Examples:
            ;vc
            ;vc tourist !alice +global
        """
        markers = [x for x in args if x.startswith('+')]
        names = [x for x in args if x and not x.startswith('+')]
        handles = await cf_common.resolve_handles(
            ctx, self.converter, names or (ctx.author,), maxcnt=25
        )
        info = await cf.user.info(handles=handles)
        contests = self.bot.cf_cache.contest_cache.get_contests_in_phase('FINISHED')

        if not markers:
            divr = sum(user.effective_rating for user in info) / len(handles)
            div1_indicators = ['div1', 'global', 'avito', 'goodbye', 'hello']
            markers = (
                ['div3']
                if divr < 1600
                else ['div2']
                if divr < 2100
                else div1_indicators
            )

        recommendations = {
            contest.id
            for contest in contests
            if contest.matches(markers)
            and not cf_common.is_nonstandard_contest(contest)
            and not any(
                cf_common.is_contest_writer(contest.id, handle) for handle in handles
            )
        }

        # Discard contests in which user has non-CE submissions.
        visited_contests = await cf_common.get_visited_contests(handles)
        recommendations -= visited_contests

        if not recommendations:
            raise CodeforcesCogError('Unable to recommend a contest')

        rec_list = list(recommendations)
        random.shuffle(rec_list)
        chosen = [
            self.bot.cf_cache.contest_cache.get_contest(contest_id)
            for contest_id in rec_list[:25]
        ]

        def make_line(c: cf.Contest) -> str:
            dur = cf_common.pretty_time_format(c.durationSeconds or 0)
            return f'{markdown.link(c.name, c.url)} {dur}'

        def make_page(chunk: Sequence[cf.Contest]) -> tuple[str, discord.Embed]:
            str_handles = ', '.join(markdown.code(handle) for handle in handles)
            message = f'Recommended contest(s) for {str_handles}'
            vc_str = '\n'.join(make_line(contest) for contest in chunk)
            embed = discord_common.cf_color_embed(description=vc_str)
            return message, embed

        pages = [make_page(chunk) for chunk in paginator.chunkify(chosen, 5)]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @commands.command(
        brief='List the contests you have partly solved, fewest problems left first',
        usage='[+text...]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def fullsolve(self, ctx: GuildContext, *args: str) -> None:
        """List the contests you have partly solved, fewest problems left first.

        Add `+text` to list only the contests whose names contain that text, such
        as `+edu`.

        Examples:
            ;fullsolve
            ;fullsolve +edu
        """
        (handle,) = await cf_common.resolve_handles(ctx, self.converter, (ctx.author,))
        tags = [x for x in args if x.startswith('+')]

        problem_to_contests = self.bot.cf_cache.problemset_cache.problem_to_contests
        contests = [
            contest
            for contest in self.bot.cf_cache.contest_cache.get_contests_in_phase(
                'FINISHED'
            )
            if (not tags or contest.matches(tags))
            and not cf_common.is_nonstandard_contest(contest)
        ]

        # subs_by_contest_id contains contest_id mapped to [list of problem.name]
        subs_by_contest_id: defaultdict[int, set[str]] = defaultdict(set)
        for sub in await cf.user.status(handle=handle):
            if sub.verdict == 'OK':
                try:
                    contest = self.bot.cf_cache.contest_cache.get_contest(
                        sub.problem.contestId
                    )
                    problem_id = (sub.problem.name, contest.startTimeSeconds)
                    for contestId in problem_to_contests[problem_id]:
                        subs_by_contest_id[contestId].add(sub.problem.name)
                except ContestNotFound:
                    pass

        # A contest without stored problems, recent or bugged, is left out.
        problem_counts = await self.bot.cf_cache.problemset_cache.get_problem_counts()
        contest_unsolved_pairs: list[tuple[cf.Contest, int, int]] = []
        for contest in contests:
            num_solved = len(subs_by_contest_id[contest.id])
            num_problems = problem_counts.get(contest.id, 0)
            if 0 < num_solved < num_problems:
                contest_unsolved_pairs.append((contest, num_solved, num_problems))

        contest_unsolved_pairs.sort(
            key=lambda p: (p[2] - p[1], -(p[0].startTimeSeconds or 0)),
        )

        if not contest_unsolved_pairs:
            raise CodeforcesCogError(
                f'{markdown.code(handle)} has no contests to fullsolve :confetti_ball:'
            )

        def make_line(entry: tuple[cf.Contest, int, int]) -> str:
            contest, solved, total = entry
            shown = markdown.link(contest.name, contest.url)
            return f'{shown}\N{EN SPACE}[{solved}/{total}]'

        def make_page(
            chunk: Sequence[tuple[cf.Contest, int, int]],
        ) -> tuple[str, discord.Embed]:
            message = f'Fullsolve list for {markdown.code(handle)}'
            full_solve_list = '\n'.join(make_line(entry) for entry in chunk)
            embed = discord_common.cf_color_embed(description=full_solve_list)
            return message, embed

        pages = [
            make_page(chunk) for chunk in paginator.chunkify(contest_unsolved_pairs, 10)
        ]
        await paginator.paginate(
            ctx.channel,
            pages,
            wait_time=5 * 60,
            set_pagenum_footers=True,
            ctx=ctx,
        )

    @staticmethod
    def getEloWinProbability(ra: float, rb: float) -> float:
        return 1.0 / (1 + 10 ** ((rb - ra) / 400.0))

    @staticmethod
    def composeRatings(
        left: float,
        right: float,
        ratings: list[tuple[int | None, int]],
    ) -> int:
        for _tt in range(20):
            r = (left + right) / 2.0

            rWinsProbability = 1.0
            for rating, count in ratings:
                prob = Codeforces.getEloWinProbability(r, rating or 0)
                rWinsProbability *= prob**count

            if rWinsProbability < 0.5:
                left = r
            else:
                right = r
        return round((left + right) / 2)

    @commands.command(
        brief="Work out a team's rating from its members' ratings",
        usage='[handles...] [+peak] [+server]',
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, 20, commands.BucketType.user)
    async def teamrate(self, ctx: GuildContext, *args: str) -> None:
        """Work out a team's rating from its members' ratings.

        Give their Codeforces handles, or members' names after `!`; without any,
        it rates you alone. Add `*2` after a handle to count it twice (up to
        `*1000`), `+peak` to use everyone's highest rating, or `+server` to
        rate everyone in this server who has linked a handle. Unrated players
        don't count.

        Examples:
            ;teamrate tourist Petr
            ;teamrate tourist*2 !alice +peak
            ;teamrate +server
        """

        (is_entire_server, peak), players = cf_common.filter_flags(
            args, ['+server', '+peak']
        )

        def rating(user: cf.User | MemberAccount) -> int | None:
            return user.maxRating if peak else user.rating

        if is_entire_server:
            res = await self.bot.user_db.handles.get_cf_users_for_guild(ctx.guild.id)
            ratings = [
                (rating(account), 1) for account in res if account.rating is not None
            ]
            user_str = '+server'
        else:
            # What each player was typed as, and how many times they count.
            team: list[tuple[str | discord.abc.User, int]] = []
            for player in players:
                name, times, multiplier = player.partition('*')
                # Refused as arguments it can't use: before Codeforces is
                # asked, so they cost no wait.
                if name in ('', '!'):
                    raise cf_common.ParamParseError('Name a player before each *.')
                # Case matters in members' names, but not in Codeforces handles.
                if not name.startswith('!'):
                    name = name.lower()
                try:
                    count = int(multiplier) if times else 1
                except ValueError:
                    raise cf_common.ParamParseError("Can't multiply by non-integer")
                if count <= 0:
                    raise cf_common.ParamParseError(
                        'How can you have nonpositive members in team?'
                    )
                if count > _TEAMRATE_MAX_COUNT:
                    raise cf_common.ParamParseError(
                        f'Count a player at most {_TEAMRATE_MAX_COUNT} times.'
                    )
                team.append((name, count))
            team = team or [(ctx.author, 1)]

            pairs = await cf_common.resolve_handle_pairs(
                ctx, self.converter, [name for name, _ in team], maxcnt=1000
            )
            handles: dict[str | discord.abc.User, list[str]] = defaultdict(list)
            for named, handle in pairs:
                handles[named].append(handle.lower())
            # A player named twice counts with the last multiplier given. +server
            # gives its own to the players named through it alone.
            handle_counts: dict[str, int] = {}
            server_count = 1
            for named, count in team:
                if named == '+server':
                    server_count = count
                else:
                    handle_counts[handles[named][0]] = count
            for handle in handles['+server']:
                handle_counts.setdefault(handle, server_count)
            # Codeforces answers in the order asked.
            users = await cf.user.info(handles=list(handle_counts))
            user_str = ', '.join(
                f'{handle}*{count}' if count > 1 else handle
                for handle, count in handle_counts.items()
            )
            ratings = [
                (rating(user), count)
                for user, count in zip(users, handle_counts.values(), strict=True)
                if user.rating
            ]

        if len(ratings) == 0:
            raise CodeforcesCogError('None of these Codeforces handles has a rating.')

        left = -100.0
        right = 10000.0
        teamRating = Codeforces.composeRatings(left, right, ratings)
        title = markdown.escape(user_str)
        if len(title) > _EMBED_TITLE_LIMIT:
            # Discord refuses a longer title. A backslash cut from what it
            # escaped would escape the ellipsis instead.
            title = title[: _EMBED_TITLE_LIMIT - 1].rstrip('\\') + '…'
        embed = discord.Embed(
            title=title,
            description=teamRating,
            color=cf.rating2rank(teamRating).color_embed,
        )
        await ctx.send(embed=embed)

    @discord_common.send_error_if(
        CodeforcesCogError, cf_common.ResolveHandleError, cf_common.FilterError
    )
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Codeforces(bot))
