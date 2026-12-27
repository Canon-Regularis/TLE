import bisect
import collections
import datetime as dt
import itertools
import math
import time
from collections.abc import Generator, Sequence
from typing import TYPE_CHECKING, Any

import discord
import matplotlib
import numpy as np
import pandas as pd
import seaborn as sns
from discord import app_commands
from discord.ext import commands
from matplotlib import (
    dates as mdates,
    lines as mlines,
    patches as patches,
)
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.ticker import MultipleLocator

from tle import constants
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    discord_common,
    graph_common as gc,
    hybrid,
    markdown,
)
from tle.util.cache import ContestNotFound
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

pd.plotting.register_matplotlib_converters()

# A user is considered active if the duration since his last contest is not
# more than this
CONTEST_ACTIVE_TIME_CUTOFF = 90 * 24 * 60 * 60  # 90 days

# How often a member can use each plot, in seconds: drawing a plot is slow,
# and most plots ask Codeforces for data first. A use counts only once the
# plot's arguments are parsed (cooldown_after_parsing), so that a mistyped
# plot costs no wait. The heaviest (cfdistrib, centile, country, visualrank)
# also run one at a time in a server (discord_common.once_at_a_time_in_server).
PLOT_COOLDOWN_SECONDS = 20

# The replies to plots of a server that has nothing to plot yet.
NO_RATED_MEMBERS_MESSAGE = (
    'No member of this server has linked a rated Codeforces handle yet.'
)
NO_COUNTRIES_MESSAGE = (
    'No member of this server has linked a Codeforces handle with a country yet.'
)
# The replies to plots with nothing to plot: no solve within the filters, no
# rating changes stored (cache.db is new or was deleted, and only the bot
# owner's ;cache ratingchanges all refills it), no gitgud problem solved, or
# no contest left by +peak.
NO_PROBLEMS_MESSAGE = 'There are no problems within the specified parameters.'
NO_RATINGS_MESSAGE = (
    'The bot has no Codeforces ratings stored yet, so there is nothing to plot. '
    'The bot owner can load them with `;cache ratingchanges all`.'
)
NO_GITGUD_MESSAGE = 'No gitgud problem solved yet, so there is nothing to plot.'
NO_PEAKS_MESSAGE = 'None of the contests plotted set a new highest rating.'
# ;plot extreme's replies when the bot has the problems of none of the
# handle's rated contests, or only problems that Codeforces hasn't rated yet,
# and its note on a plot that leaves some of the contests out.
NO_EXTREMES_MESSAGE = (
    "The bot doesn't have the problems of `{handle}`'s contests yet, so there "
    'is nothing to plot.'
)
NO_RATED_EXTREMES_MESSAGE = (
    "Codeforces hasn't rated the problems of `{handle}`'s contests yet, so "
    'there is nothing to plot.'
)
EXTREMES_LEFT_OUT_NOTE = (
    "Leaves out {count} contests whose problems the bot doesn't have yet."
)
EXTREMES_LEFT_OUT_ONE_NOTE = (
    "Leaves out 1 contest whose problems the bot doesn't have yet."
)


class GraphCogError(commands.CommandError):
    pass


# The bounds of the numbers that plots take in their arguments: beyond them,
# the dates or sizes they work out no longer fit.
MAX_PHASE_DAYS = 10000
MAX_BIN_SIZE = 1000
MAX_POINT_SIZE = 100
# The most rated contests cfdistrib may ask a user to have taken.
MAX_CONTEST_CUTOFF = 1000


def _whole_number(arg: str, prefix: str, low: int, high: int) -> int:
    """The number that ``arg``, ``prefix`` and then decimal digits, gives;
    refused unless it is from ``low`` to ``high``.
    """
    value = arg[len(prefix) :]
    # isdigit would also take such as '²', which int() refuses.
    if value.isdecimal() and len(value) <= len(str(high)):
        number = int(value)
        if low <= number <= high:
            return number
    raise cf_common.ParamParseError(
        f'{markdown.code(arg)}: give a whole number from {low} to {high}.'
    )


def nice_sub_type(types: list[str]) -> list[str]:
    nice_map = {
        'CONTESTANT': 'Contest: {}',
        'OUT_OF_COMPETITION': 'Unofficial: {}',
        'VIRTUAL': 'Virtual: {}',
        'PRACTICE': 'Practice: {}',
    }
    return [nice_map[t] for t in types]


def _plot_rating(
    ax: Axes, plot_data: Generator[tuple[list[int], list[Any]], None, None], mark: str
) -> None:
    for ratings, when in plot_data:
        ax.plot(
            when,
            ratings,
            linestyle='-',
            marker=mark,
            markersize=3,
            markerfacecolor='white',
            markeredgewidth=0.5,
        )
    gc.plot_rating_bg(ax, cf.RATED_RANKS)


def _plot_rating_by_date(
    fig: Figure, ax: Axes, resp: list[list[cf.RatingChange]], mark: str = 'o'
) -> None:
    def gen_plot_data() -> Generator[tuple[list[int], list[dt.datetime]], None, None]:
        for rating_changes in resp:
            ratings: list[int] = []
            times: list[dt.datetime] = []
            for rating_change in rating_changes:
                ratings.append(rating_change.newRating)
                times.append(
                    dt.datetime.fromtimestamp(rating_change.ratingUpdateTimeSeconds)
                )
            yield (ratings, times)

    _plot_rating(ax, gen_plot_data(), mark)
    fig.autofmt_xdate()


def _plot_rating_by_contest(
    ax: Axes, resp: list[list[cf.RatingChange]], mark: str = 'o'
) -> None:
    def gen_plot_data() -> Generator[tuple[list[int], list[int]], None, None]:
        for rating_changes in resp:
            ratings: list[int] = []
            indices: list[int] = []
            index = 1
            for rating_change in rating_changes:
                ratings.append(rating_change.newRating)
                indices.append(index)
                index += 1
            yield (ratings, indices)

    _plot_rating(ax, gen_plot_data(), mark)


def _classify_submissions(
    submissions: list[cf.Submission],
) -> dict[str, list[cf.Submission]]:
    solved_by_type: dict[str, list[cf.Submission]] = {
        sub_type: [] for sub_type in cf.PARTICIPANT_TYPES
    }
    for submission in submissions:
        solved_by_type[submission.author.participantType].append(submission)
    return solved_by_type


def _plot_scatter(
    ax: Axes,
    regular: list[tuple[dt.datetime, int | None]],
    practice: list[tuple[dt.datetime, int | None]],
    virtual: list[tuple[dt.datetime, int | None]],
    point_size: int,
) -> None:
    for contest in [practice, regular, virtual]:
        if contest:
            times, ratings = zip(*contest, strict=False)
            ax.scatter(times, ratings, zorder=10, s=point_size)


def _running_mean(x: list[float], bin_size: int) -> list[float]:
    n = len(x)

    cum_sum: list[float] = [0] * (n + 1)
    for i in range(n):
        cum_sum[i + 1] = x[i] + cum_sum[i]

    res: list[float] = [0] * (n - bin_size + 1)
    for i in range(bin_size, n + 1):
        res[i - bin_size] = (cum_sum[i] - cum_sum[i - bin_size]) / bin_size

    return res


def _get_extremes(
    contest: cf.Contest, problemset: list[cf.Problem], submissions: list[cf.Submission]
) -> tuple[int | None, int | None]:
    def in_contest(sub: cf.Submission) -> bool:
        return sub.author.participantType == 'CONTESTANT' or (
            cf_common.is_rated_for_onsite_contest(contest)
            and sub.author.participantType == 'OUT_OF_COMPETITION'
        )

    problemset = [prob for prob in problemset if prob.rating is not None]
    submissions = [
        sub for sub in submissions if in_contest(sub) and sub.problem.rating is not None
    ]
    solved: dict[str, int] = {
        sub.problem.index: rating
        for sub in submissions
        if sub.verdict == 'OK' and (rating := sub.problem.rating) is not None
    }
    max_solved: int | None = max(solved.values(), default=None)
    min_unsolved: int | None = min(
        (
            r
            for prob in problemset
            if prob.index not in solved and (r := prob.rating) is not None
        ),
        default=None,
    )
    return min_unsolved, max_solved


def _plot_extreme(
    fig: Figure,
    ax: Axes,
    handle: str,
    rating: int,
    packed_contest_subs_problemset: list[
        tuple[cf.Contest, list[cf.Problem], list[cf.Submission]]
    ],
    solved: bool,
    unsolved: bool,
    legend: bool,
) -> None:
    extremes = [
        (
            dt.datetime.fromtimestamp(end_time),
            _get_extremes(contest, problemset, subs),
        )
        for contest, problemset, subs in packed_contest_subs_problemset
        if (end_time := contest.end_time) is not None
    ]
    regular = []
    fullsolves = []
    nosolves = []
    for t, (mn, mx) in extremes:
        if mn and mx:
            regular.append((t, mn, mx))
        elif mx:
            fullsolves.append((t, mx))
        elif mn:
            nosolves.append((t, mn))
        else:
            # No rated problems in the contest, which means rating is not yet
            # available for problems in this contest. Skip this data point.
            pass

    solvedcolor = 'tab:orange'
    unsolvedcolor = 'tab:blue'
    linecolor = '#00000022'
    outlinecolor = '#00000022'

    def scatter_outline(*args: Any, **kwargs: Any) -> None:
        ax.scatter(*args, **kwargs)
        kwargs['zorder'] -= 1
        kwargs['color'] = outlinecolor
        if kwargs['marker'] == '*':
            kwargs['s'] *= 3
        elif kwargs['marker'] == 's':
            kwargs['s'] *= 1.5
        else:
            kwargs['s'] *= 2
        if 'alpha' in kwargs:
            del kwargs['alpha']
        if 'label' in kwargs:
            del kwargs['label']
        ax.scatter(*args, **kwargs)

    # Every contest may be fully solved, or not solved at all.
    if regular:
        time_scatter, plot_min, plot_max = zip(*regular, strict=False)
        if unsolved:
            scatter_outline(
                time_scatter,
                plot_min,
                zorder=10,
                s=14,
                marker='o',
                color=unsolvedcolor,
                label='Easiest unsolved',
            )
        if solved:
            scatter_outline(
                time_scatter,
                plot_max,
                zorder=10,
                s=14,
                marker='o',
                color=solvedcolor,
                label='Hardest solved',
            )

    if solved and unsolved:
        for t, mn, mx in regular:
            span = mlines.Line2D((t, t), (mn, mx), color=linecolor)  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
            ax.add_line(span)

    if fullsolves:
        scatter_outline(
            *zip(*fullsolves, strict=False),
            zorder=15,
            s=42,
            marker='*',
            color=solvedcolor,
        )
    if nosolves:
        scatter_outline(
            *zip(*nosolves, strict=False),
            zorder=15,
            s=32,
            marker='X',
            color=unsolvedcolor,
        )

    if legend:
        # The labelled points, given explicitly: there may be none, and then
        # matplotlib would warn about a legend that has only its title.
        handles, _ = ax.get_legend_handles_labels()
        ax.legend(
            handles=handles,
            title=f'{handle}: {rating}',
            title_fontsize=matplotlib.rcParams['legend.fontsize'],
            loc='upper left',
        ).set_zorder(20)
    gc.plot_rating_bg(ax, cf.RATED_RANKS)
    fig.autofmt_xdate()


def _rotate_x_labels(ax: Axes, rotation: float) -> None:
    """Turn the x tick labels by ``rotation`` degrees, right-aligned, as
    ``pyplot.xticks(rotation=..., horizontalalignment='right')`` did."""
    for label in ax.get_xticklabels():
        label.set_rotation(rotation)
        label.set_horizontalalignment('right')


def _plot_average(
    ax: Axes,
    practice: list[tuple[dt.datetime, int | None]],
    bin_size: int,
    label: str = '',
) -> None:
    if len(practice) > bin_size:
        sub_times, ratings = map(list, zip(*practice, strict=False))

        sub_timestamps = [sub_time.timestamp() for sub_time in sub_times]
        mean_sub_timestamps = _running_mean(sub_timestamps, bin_size)
        mean_sub_times = [
            dt.datetime.fromtimestamp(timestamp) for timestamp in mean_sub_timestamps
        ]
        mean_ratings = _running_mean(ratings, bin_size)

        ax.plot(
            mean_sub_times,  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
            mean_ratings,
            linestyle='-',
            marker='',
            markerfacecolor='white',
            markeredgewidth=0.5,
            label=label,
        )


class Graphs(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot: 'TLEBot' = bot
        self.converter: commands.MemberConverter = commands.MemberConverter()

    @hybrid.group(brief='Show the graph commands', fallback='show')
    async def plot(self, ctx: GuildContext) -> None:
        """Show the graph commands, which plot Codeforces ratings and solved problems.

        Of the plots, only /plot distrib and /plot cfdistrib are slash commands:
        type the others after ;plot, such as ;plot rating. Most of them plot the
        Codeforces handles you name, or yours if you name none. For the handle
        a member linked, type `!` and their name: `!Alice`, or `"!Alice Smith"`
        if the name has spaces. If several members have the name, put `!` before
        a mention of the one you mean, or before their ID.

        The plots of solved problems also take these filters, in any order:
        - `+contest`, `+outof`, `+virtual`, `+practice`: only problems solved that way
        - `+team`: count solutions by teams too
        - `+dp`, `~math`: only problems with a tag, or without it
        - `r>=1500`, `r<=2000`: only problems rated at least, or at most, that
        - `d>=2024`, `d<01062025`: only solves from, or before, a date
        - `c+div2`: only contests whose names contain that text
        - `i+A`: only problems with that index in their contest

        `+outof` means out of competition, which the plots call unofficial.
        Part of a tag is enough, such as `+binary` for binary search. Dates
        are yyyy, mmyyyy or ddmmyyyy.

        Examples:
            /plot distrib
            ;plot rating
            ;plot rating tourist !Alice
            ;plot solved +contest r>=1600 d>=2024
        """
        await ctx.send_help(ctx.command)

    @plot.command(
        brief='Plot your Codeforces rating over time',
        usage='[handles...] [+zoom] [+number] [+peak] [d>=date] [d<date]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def rating(self, ctx: GuildContext, *args: str) -> None:
        """Plot your Codeforces rating over time; name up to 5 handles to plot
        theirs instead. Add any of these:
        - `+zoom`: fit the graph to the ratings
        - `+number`: number the contests instead of dating them
        - `+peak`: plot only the contests that set a new highest rating
        - `d>=2024`, `d<2025`: only contests from, or before, a date

        Examples:
            ;plot rating
            ;plot rating tourist !Alice +zoom
            ;plot rating +peak d>=2024
        """

        (zoom, number, peak), remaining = cf_common.filter_flags(
            args, ['+zoom', '+number', '+peak']
        )
        filt = cf_common.SubFilter()
        remaining = filt.parse(remaining)
        handles = await cf_common.resolve_handles(
            ctx, self.converter, remaining or (ctx.author,)
        )
        resp = [await cf.user.rating(handle=handle) for handle in handles]
        resp = [filt.filter_rating_changes(rating_changes) for rating_changes in resp]

        if not any(resp):
            handles_str = ', '.join(markdown.code(handle) for handle in handles)
            if len(handles) == 1:
                message = f'User {handles_str} is not rated'
            else:
                message = f'None of the given users {handles_str} are rated'
            raise GraphCogError(message)

        def max_prefix(user: list[cf.RatingChange]) -> list[cf.RatingChange]:
            max_rate = 0
            res: list[cf.RatingChange] = []
            for data in user:
                # A first contest rises from 0, so it gives the first peak:
                # since 2020 a newcomer's often ends far below 1500.
                if data.newRating >= data.oldRating and data.newRating >= max_rate:
                    max_rate = data.newRating
                    res.append(data)
            return res

        if peak:
            resp = [max_prefix(user) for user in resp]
            if not any(resp):
                raise GraphCogError(NO_PEAKS_MESSAGE)

        current_ratings = [
            rating_changes[-1].newRating if rating_changes else 'Unrated'
            for rating_changes in resp
        ]
        labels: list[Any] = [
            gc.StrWrap(f'{handle} ({rating})')
            for handle, rating in zip(handles, current_ratings, strict=False)
        ]

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_prop_cycle(gc.rating_color_cycler)
            if number:
                _plot_rating_by_contest(ax, resp)
            else:
                _plot_rating_by_date(fig, ax, resp)
            ax.legend(
                labels,
                bbox_to_anchor=(0, 1, 1, 0),
                loc='lower left',
                mode='expand',
                ncol=2,
            )

            if not zoom:
                min_rating = 1100
                max_rating = 1800
                for rating_changes in resp:
                    for rating in rating_changes:
                        min_rating = min(min_rating, rating.newRating)
                        max_rating = max(max_rating, rating.newRating)
                ax.set_ylim(min_rating - 100, max_rating + 200)

        embed = discord_common.cf_color_embed(title='Rating graph on Codeforces')
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot your hardest solved and easiest unsolved problem in each contest',
        usage='[handle] [+solved] [+unsolved] [+nolegend]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def extreme(self, ctx: GuildContext, *args: str) -> None:
        """For each rated contest you took part in, plot the rating of the
        hardest problem you solved in it and of the easiest one you didn't.
        Name a handle to plot theirs instead. Add any of these:
        - `+solved`: plot only the hardest problems solved
        - `+unsolved`: plot only the easiest problems not solved
        - `+nolegend`: leave the legend out

        Examples:
            ;plot extreme
            ;plot extreme tourist +solved
        """
        (solved, unsolved, nolegend), remaining = cf_common.filter_flags(
            args, ['+solved', '+unsolved', '+nolegend']
        )
        (legend,) = cf_common.negate_flags(nolegend)
        if not solved and not unsolved:
            solved = unsolved = True

        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, remaining or (ctx.author,), maxcnt=1
        )
        ratingchanges = await cf.user.rating(handle=handle)
        if not ratingchanges:
            raise GraphCogError(f'User {markdown.code(handle)} is not rated')

        # The contests whose problems the bot has; the others are left out.
        problemsets = await self.bot.cf_cache.problemset_cache.get_problemsets(
            change.contestId for change in ratingchanges
        )
        contests: list[tuple[cf.Contest, list[cf.Problem]]] = []
        for change in ratingchanges:
            problemset = problemsets.get(change.contestId)
            if problemset is None:
                continue
            try:
                contest = self.bot.cf_cache.contest_cache.get_contest(change.contestId)
            except ContestNotFound:
                continue
            contests.append((contest, problemset))
        if not contests:
            raise GraphCogError(NO_EXTREMES_MESSAGE.format(handle=handle))
        # Only a contest with a rated problem gives a point, and Codeforces
        # rates a contest's problems days after it ends.
        if not any(
            problem.rating is not None
            for _, problemset in contests
            for problem in problemset
        ):
            raise GraphCogError(NO_RATED_EXTREMES_MESSAGE.format(handle=handle))
        left_out = len(ratingchanges) - len(contests)

        subs_by_contest_id: dict[int, list[cf.Submission]] = {
            contest.id: [] for contest, _ in contests
        }
        for sub in await cf.user.status(handle=handle):
            if sub.contestId in subs_by_contest_id:
                subs_by_contest_id[sub.contestId].append(sub)

        packed_contest_subs_problemset = [
            (contest, problemset, subs_by_contest_id[contest.id])
            for contest, problemset in contests
        ]

        rating = max(
            ratingchanges, key=lambda change: change.ratingUpdateTimeSeconds
        ).newRating

        def draw(fig: Figure, ax: Axes) -> None:
            _plot_extreme(
                fig,
                ax,
                handle,
                rating,
                packed_contest_subs_problemset,
                solved,
                unsolved,
                legend,
            )

        embed = discord_common.cf_color_embed(title='Codeforces extremes graph')
        if left_out == 1:
            embed.description = EXTREMES_LEFT_OUT_ONE_NOTE
        elif left_out:
            embed.description = EXTREMES_LEFT_OUT_NOTE.format(count=left_out)
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot how many problems of each rating you have solved',
        usage='[handles...] [filters...]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def solved(self, ctx: GuildContext, *args: str) -> None:
        """Plot how many problems of each rating you have solved; name up to 5
        handles to plot theirs instead. For a single handle, each bar shows how
        the problems were solved: in a contest, unofficially, virtually or in
        practice. It takes the filters that /help plot lists.

        Examples:
            ;plot solved
            ;plot solved tourist !Alice
            ;plot solved +practice +dp r>=1600
        """
        filt = cf_common.SubFilter()
        remaining = filt.parse(args)
        handles = await cf_common.resolve_handles(
            ctx, self.converter, remaining or (ctx.author,)
        )
        resp = [await cf.user.status(handle=handle) for handle in handles]
        all_solved_subs = [filt.filter_subs(submissions) for submissions in resp]

        if not any(all_solved_subs):
            raise GraphCogError(NO_PROBLEMS_MESSAGE)

        if len(handles) == 1:
            # Display solved problem separately by type for a single user.
            handle, solved_by_type = (
                handles[0],
                _classify_submissions(all_solved_subs[0]),
            )
            # An unrated problem has no place on a rating histogram.
            all_ratings = [
                [
                    sub.problem.rating
                    for sub in solved_by_type[sub_type]
                    if sub.problem.rating is not None
                ]
                for sub_type in filt.types
            ]

            nice_names = nice_sub_type(filt.types)
            labels: list[Any] = [
                name.format(len(ratings))
                for name, ratings in zip(nice_names, all_ratings, strict=False)
            ]

            step = 100
            # shift the range to center the text
            hist_bins = list(
                range(filt.rlo - step // 2, filt.rhi + step // 2 + 1, step)
            )
            total = sum(map(len, all_ratings))

            def draw_bars(ax: Axes) -> None:
                ax.hist(all_ratings, stacked=True, bins=hist_bins, label=labels)
                ax.legend(
                    title=f'{handle}: {total}',
                    title_fontsize=matplotlib.rcParams['legend.fontsize'],
                    loc='upper right',
                )

        else:
            all_ratings = [
                [
                    sub.problem.rating
                    for sub in solved_subs
                    if sub.problem.rating is not None
                ]
                for solved_subs in all_solved_subs
            ]
            labels = [
                gc.StrWrap(f'{handle}: {len(ratings)}')
                for handle, ratings in zip(handles, all_ratings, strict=False)
            ]

            step = 200 if filt.rhi - filt.rlo > 3000 // len(handles) else 100
            hist_bins = list(
                range(filt.rlo - step // 2, filt.rhi + step // 2 + 1, step)
            )

            def draw_bars(ax: Axes) -> None:
                ax.hist(all_ratings, bins=hist_bins)
                ax.legend(labels, loc='upper right')

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_xlabel('Problem rating')
            ax.set_ylabel('Number solved')
            draw_bars(ax)

        embed = discord_common.cf_color_embed(
            title='Histogram of problems solved on Codeforces'
        )
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot how many problems you have solved over time',
        usage='[handles...] [phase_days=1] [filters...]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def hist(self, ctx: GuildContext, *args: str) -> None:
        """Plot how many problems you have solved over time; name up to 5
        handles to plot theirs instead. It takes the filters that /help plot
        lists, and `phase_days=7` to make each bar at least 7 days long rather
        than 1, up to 10000.

        Examples:
            ;plot hist
            ;plot hist !Alice phase_days=7
            ;plot hist +contest d>=2024
        """
        filt = cf_common.SubFilter()
        remaining = filt.parse(args)
        phase_days = 1
        handle_list: list[str] = []
        for arg in remaining:
            if arg[0:11] == 'phase_days=':
                phase_days = _whole_number(arg, 'phase_days=', 1, MAX_PHASE_DAYS)
            else:
                handle_list.append(arg)

        phase_time = dt.timedelta(days=phase_days)

        handles = await cf_common.resolve_handles(
            ctx, self.converter, handle_list or (ctx.author,)
        )
        resp = [await cf.user.status(handle=handle) for handle in handles]
        all_solved_subs = [filt.filter_subs(submissions) for submissions in resp]

        if not any(all_solved_subs):
            raise GraphCogError(NO_PROBLEMS_MESSAGE)

        if len(handles) == 1:
            handle, solved_by_type = (
                handles[0],
                _classify_submissions(all_solved_subs[0]),
            )
            all_times = [
                [
                    dt.datetime.fromtimestamp(sub.creationTimeSeconds)
                    for sub in solved_by_type[sub_type]
                ]
                for sub_type in filt.types
            ]

            nice_names = nice_sub_type(filt.types)
            labels: list[Any] = [
                name.format(len(times))
                for name, times in zip(nice_names, all_times, strict=False)
            ]

            dlo = min(itertools.chain.from_iterable(all_times)).date()
            dhi = min(
                dt.datetime.today() + dt.timedelta(days=1),
                dt.datetime.fromtimestamp(filt.dhi),
            ).date()
            phase_cnt = math.ceil((dhi - dlo) / phase_time)
            total = sum(map(len, all_times))

            def draw_bars(ax: Axes) -> None:
                ax.hist(
                    all_times,  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
                    stacked=True,
                    label=labels,
                    range=(dhi - phase_cnt * phase_time, dhi),  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
                    bins=min(40, phase_cnt),
                )
                ax.legend(
                    title=f'{handle}: {total}',
                    title_fontsize=matplotlib.rcParams['legend.fontsize'],
                )

        else:
            all_times = [
                [
                    dt.datetime.fromtimestamp(sub.creationTimeSeconds)
                    for sub in solved_subs
                ]
                for solved_subs in all_solved_subs
            ]

            # StrWrap keeps a label that begins with _ in the legend.
            labels = [
                gc.StrWrap(f'{handle}: {len(times)}')
                for handle, times in zip(handles, all_times, strict=False)
            ]

            dlo = min(itertools.chain.from_iterable(all_times)).date()
            dhi = min(
                dt.datetime.today() + dt.timedelta(days=1),
                dt.datetime.fromtimestamp(filt.dhi),
            ).date()
            phase_cnt = math.ceil((dhi - dlo) / phase_time)

            def draw_bars(ax: Axes) -> None:
                ax.hist(
                    all_times,  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
                    range=(dhi - phase_cnt * phase_time, dhi),  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
                    bins=min(40 // len(handles), phase_cnt),
                )
                ax.legend(labels)

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_xlabel('Time')
            ax.set_ylabel('Number solved')
            draw_bars(ax)
            # NOTE: In case of nested list, matplotlib decides type using 1st
            # sublist, it assumes float when 1st sublist is empty.
            # Hence explicitly assigning locator and formatter is must here.
            locator = mdates.AutoDateLocator()
            ax.xaxis.set_major_locator(locator)
            ax.xaxis.set_major_formatter(mdates.AutoDateFormatter(locator))
            fig.autofmt_xdate()

        embed = discord_common.cf_color_embed(
            title='Histogram of number of solved problems over time'
        )
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot the running total of problems you have solved over time',
        usage='[handles...] [filters...]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def curve(self, ctx: GuildContext, *args: str) -> None:
        """Plot the running total of problems you have solved over time; name up
        to 5 handles to plot theirs instead. It takes the filters that /help
        plot lists.

        Examples:
            ;plot curve
            ;plot curve tourist !Alice r>=1900
        """
        filt = cf_common.SubFilter()
        remaining = filt.parse(args)
        handles = await cf_common.resolve_handles(
            ctx, self.converter, remaining or (ctx.author,)
        )
        resp = [await cf.user.status(handle=handle) for handle in handles]
        all_solved_subs = [filt.filter_subs(submissions) for submissions in resp]

        if not any(all_solved_subs):
            raise GraphCogError(NO_PROBLEMS_MESSAGE)

        all_times = [
            [dt.datetime.fromtimestamp(sub.creationTimeSeconds) for sub in solved_subs]
            for solved_subs in all_solved_subs
        ]
        end = min(dt.datetime.now(), dt.datetime.fromtimestamp(filt.dhi))
        labels = [
            gc.StrWrap(f'{handle}: {len(times)}')
            for handle, times in zip(handles, all_times, strict=False)
        ]

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_xlabel('Time')
            ax.set_ylabel('Cumulative solve count')
            for times in all_times:
                cumulative_solve_count = list(range(1, len(times) + 1)) + [len(times)]
                ax.plot(times + [end], cumulative_solve_count)  # type: ignore[arg-type]  # matplotlib takes dates through its unit converters
            ax.legend(labels)  # type: ignore[arg-type]  # StrWrap keeps a label that begins with _ shown
            fig.autofmt_xdate()

        embed = discord_common.cf_color_embed(
            title='Curve of number of solved problems over time'
        )
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot the problems you solved by rating and date, over your rating graph',
        aliases=['chilli'],
        usage='[handle] [b=10] [s=3] [+nolegend] [filters...]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def scatter(self, ctx: GuildContext, *args: str) -> None:
        """Plot a point for each problem you solved, at its rating and the date
        you solved it, over your rating graph; name a handle to plot theirs
        instead. A line shows the moving average of the ratings of your practice
        problems, over 10 problems. It takes the filters that /help plot lists,
        and any of these:
        - `b=20`: average over 20 problems instead, up to 1000
        - `s=5`: make the points bigger, from 1 to 100; 3 by default
        - `+nolegend`: leave the legend out

        Examples:
            ;plot scatter
            ;plot scatter tourist b=20
            ;plot scatter +practice d>=2024
        """
        (nolegend,), remaining = cf_common.filter_flags(args, ['+nolegend'])
        (legend,) = cf_common.negate_flags(nolegend)
        filt = cf_common.SubFilter()
        remaining = filt.parse(remaining)
        handle, bin_size, point_size = None, 10, 3
        for arg in remaining:
            if arg[0:2] == 'b=':
                bin_size = _whole_number(arg, 'b=', 1, MAX_BIN_SIZE)
            elif arg[0:2] == 's=':
                point_size = _whole_number(arg, 's=', 1, MAX_POINT_SIZE)
            else:
                if handle:
                    raise GraphCogError('Only one handle allowed.')
                handle = arg

        (handle,) = await cf_common.resolve_handles(
            ctx, self.converter, (handle or ctx.author,)
        )
        rating_resp = [await cf.user.rating(handle=handle)]
        rating_resp = [
            filt.filter_rating_changes(rating_changes) for rating_changes in rating_resp
        ]
        submissions = filt.filter_subs(await cf.user.status(handle=handle))

        def extract_time_and_rating(
            submissions: list[cf.Submission],
        ) -> list[tuple[dt.datetime, int | None]]:
            return [
                (dt.datetime.fromtimestamp(sub.creationTimeSeconds), sub.problem.rating)
                for sub in submissions
            ]

        if not any(submissions):
            raise GraphCogError(f'No submissions for user `{handle}`')

        solved_by_type = _classify_submissions(submissions)
        regular = extract_time_and_rating(
            solved_by_type['CONTESTANT'] + solved_by_type['OUT_OF_COMPETITION']
        )
        practice = extract_time_and_rating(solved_by_type['PRACTICE'])
        virtual = extract_time_and_rating(solved_by_type['VIRTUAL'])

        labels = []
        if practice:
            labels.append('Practice')
        if regular:
            labels.append('Regular')
        if virtual:
            labels.append('Virtual')

        def draw(fig: Figure, ax: Axes) -> None:
            _plot_scatter(ax, regular, practice, virtual, point_size)
            if legend:
                ax.legend(
                    labels,
                    bbox_to_anchor=(0, 1, 1, 0),
                    loc='lower left',
                    mode='expand',
                    ncol=3,
                )
            _plot_average(ax, practice, bin_size)
            _plot_rating_by_date(fig, ax, rating_resp, mark='')

            # zoom
            ymin, ymax = ax.get_ylim()
            ax.set_ylim(max(ymin, filt.rlo - 100), min(ymax, filt.rhi + 100))

        embed = discord_common.cf_color_embed(
            title=f'Rating vs solved problem rating for {markdown.escape(handle)}'
        )
        await gc.send_plot(ctx, draw, embed)

    async def _rating_hist(
        self,
        ctx: GuildContext,
        ratings: list[int],
        mode: str,
        binsize: int,
        title: str,
    ) -> None:
        """Send a histogram of ``ratings`` in bands of ``binsize``, its numbers
        of users on a log scale if ``mode`` is 'log'. The caller checks that
        ``mode`` is 'log' or 'normal'.
        """
        ratings = [r for r in ratings if r >= 0]
        assert ratings, 'Cannot histogram plot empty list of ratings'

        assert 100 % binsize == 0  # because bins is semi-hardcoded
        bins = 1 + max(ratings) // binsize

        colors = []
        low, high = 0, binsize * bins
        for rank in cf.RATED_RANKS:
            assert rank.low is not None and rank.high is not None
            assert rank.color_embed is not None
            for _r in range(max(rank.low, low), min(rank.high, high), binsize):
                colors.append('#' + '%06x' % rank.color_embed)
        assert len(colors) == bins, f'Expected {bins} colors, got {len(colors)}'

        height = [0] * bins
        for r in ratings:
            height[r // binsize] += 1

        csum = 0
        cent = [0]
        users = sum(height)
        for h in height:
            csum += h
            cent.append(round(100 * csum / users))

        x = [k * binsize for k in range(bins)]
        label = [f'{r} ({c})' for r, c in zip(x, cent, strict=False)]

        left, right = 0, bins - 1
        while not height[left]:
            left += 1
        while not height[right]:
            right -= 1
        x = x[left : right + 1]
        cent = cent[left : right + 1]
        label = label[left : right + 1]
        colors = colors[left : right + 1]
        height = height[left : right + 1]

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_xlim(left * binsize - binsize // 2, right * binsize + binsize // 2)
            ax.bar(
                x,
                height,
                binsize * 0.9,
                color=colors,
                linewidth=0,
                tick_label=label,
                log=(mode == 'log'),
            )
            ax.tick_params(axis='x', labelrotation=45)
            ax.set_xlabel('Rating')
            ax.set_ylabel('Number of users')

        embed = discord_common.cf_color_embed(title=title)
        await gc.send_plot(ctx, draw, embed, figsize=(15, 5))

    @plot.command(brief="Plot the rating distribution of this server's members")
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def distrib(self, ctx: GuildContext) -> None:
        """Plot the Codeforces rating distribution of this server's members who
        have linked a rated handle.

        Examples:
            /plot distrib
            ;plot distrib
        """

        def in_purgatory(userid: int) -> bool:
            member = ctx.guild.get_member(int(userid))
            return not member or discord_common.has_role(
                member, constants.TLE_PURGATORY
            )

        # Drawing the plot can take longer than the 3 seconds a slash command
        # has to answer, so typing defers the answer first.
        async with ctx.typing():
            res = await self.bot.user_db.get_cf_users_for_guild(ctx.guild.id)
            ratings = [
                cf_user.rating
                for user_id, cf_user in res
                if cf_user.rating is not None and not in_purgatory(user_id)
            ]
            if not ratings:
                raise GraphCogError(NO_RATED_MEMBERS_MESSAGE)
            await self._rating_hist(
                ctx,
                ratings,
                'normal',
                binsize=100,
                title='Rating distribution of server members',
            )

    @plot.command(
        brief='Plot the rating distribution of Codeforces users',
        cooldown_after_parsing=True,
    )
    @app_commands.describe(
        mode='The scale for the numbers of users: log or normal; log if left out',
        activity=(
            'Which users count: active (a rated contest in the last 90 days) or '
            'all; active if left out'
        ),
        contest_cutoff=(
            'The fewest rated contests a user needs to count, up to 1000; 5 if left out'
        ),
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    @discord_common.once_at_a_time_in_server()
    async def cfdistrib(
        self,
        ctx: GuildContext,
        mode: str = 'log',
        activity: str = 'active',
        contest_cutoff: commands.Range[int, 0, MAX_CONTEST_CUTOFF] = 5,
    ) -> None:
        """Plot the rating distribution of Codeforces users: by default, those
        with at least 5 rated contests and one in the last 90 days, with the
        numbers of users on a log scale.

        Examples:
            /plot cfdistrib
            /plot cfdistrib mode:normal activity:all
            ;plot cfdistrib normal all 10
        """
        if mode not in ('log', 'normal'):
            raise GraphCogError('Mode should be either `log` or `normal`')
        if activity not in ('active', 'all'):
            raise GraphCogError('Activity should be either `active` or `all`')

        time_cutoff = (
            int(time.time()) - CONTEST_ACTIVE_TIME_CUTOFF if activity == 'active' else 0
        )
        cache = self.bot.cf_cache.rating_changes_cache
        # Finding the users goes through every rating change on Codeforces,
        # and drawing them takes time too: more than the 3 seconds a slash
        # command has to answer, so typing defers the answer first.
        async with ctx.typing():
            handles = await cache.get_users_with_more_than_n_contests(
                time_cutoff, contest_cutoff
            )
            if not handles:
                raise GraphCogError('No Codeforces users meet the specified criteria')
            ratings = [
                rating
                for handle in handles
                if (rating := cache.get_current_rating(handle)) is not None
            ]
            title = f'Rating distribution of {activity} Codeforces users ({mode} scale)'
            await self._rating_hist(ctx, ratings, mode, binsize=100, title=title)

    @plot.command(
        brief='Plot the percentile of each Codeforces rating, marking yours',
        usage='[handles...] [+zoom] [+exact] [+nomarker]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    @discord_common.once_at_a_time_in_server()
    async def centile(self, ctx: GuildContext, *args: str) -> None:
        """Plot the percentile of each Codeforces rating: the percentage of
        rated users below it. It marks you, or up to 50 handles you name. Add
        any of these:
        - `+zoom`: zoom in on the handles marked
        - `+exact`: show their percentiles
        - `+nomarker`: mark nobody

        Examples:
            ;plot centile
            ;plot centile tourist !Alice +exact
            ;plot centile +nomarker
        """
        (zoom, nomarker, exact), remaining = cf_common.filter_flags(
            args, ['+zoom', '+nomarker', '+exact']
        )
        # Prepare data
        intervals: list[tuple[int, int]] = [
            (rank.low, rank.high)
            for rank in cf.RATED_RANKS
            if rank.low is not None and rank.high is not None
        ]
        colors: list[str] = [
            rank.color_graph for rank in cf.RATED_RANKS if rank.color_graph is not None
        ]

        all_ratings = self.bot.cf_cache.rating_changes_cache.get_all_ratings()
        if not all_ratings:
            raise GraphCogError(NO_RATINGS_MESSAGE)
        ratings = np.array(sorted(all_ratings))
        n = len(ratings)
        perc = 100 * np.arange(n) / n

        users_to_mark = {}
        if not nomarker:
            handles = await cf_common.resolve_handles(
                ctx, self.converter, remaining or (ctx.author,), mincnt=0, maxcnt=50
            )
            infos = await cf.user.info(handles=handles)

            for info in infos:
                if info.rating is None:
                    raise GraphCogError(f'User `{info.handle}` is not rated')
                ix = bisect.bisect_left(ratings, info.rating)
                cent = 100 * ix / len(ratings)
                users_to_mark[info.handle] = info.rating, cent

        if users_to_mark:
            ymin: float = min(point[1] for point in users_to_mark.values())
            ymax: float = max(point[1] for point in users_to_mark.values())
            if zoom:
                ymargin = max(0.5, (ymax - ymin) * 0.1)
                ymin -= ymargin
                ymax += ymargin
            else:
                ymin = min(-1.5, ymin - 8)
                ymax = max(101.5, ymax + 8)
        else:
            ymin, ymax = -1.5, 101.5

        if users_to_mark and zoom:
            xmin: float = min(point[0] for point in users_to_mark.values())
            xmax: float = max(point[0] for point in users_to_mark.values())
            xmargin = max(20, (xmax - xmin) * 0.1)
            xmin -= xmargin
            xmax += xmargin
        else:
            xmin, xmax = float(ratings[0]), float(ratings[-1])

        def draw(fig: Figure, ax: Axes) -> None:
            ax.plot(ratings, perc, color='#00000099')

            ax.set_xlabel('Rating')
            ax.set_ylabel('Percentile')

            for pos in ['right', 'top', 'bottom', 'left']:
                ax.spines[pos].set_visible(False)
            ax.tick_params(axis='both', which='both', length=0)

            # Color intervals by rank
            for interval, color in zip(intervals, colors, strict=False):
                alpha = '99'
                left, right = interval
                col = color + alpha
                rect = patches.Rectangle(
                    (left, -50), right - left, 200, edgecolor='none', facecolor=col
                )
                ax.add_patch(rect)

            ax.set_xlim(xmin, xmax)
            ax.set_ylim(ymin, ymax)

            # Mark users in plot
            for user, point in users_to_mark.items():
                astr = f'{user} ({round(point[1], 2)})' if exact else user
                apos = (
                    ('left', 'top')
                    if point[0] <= (xmax + xmin) // 2
                    else ('right', 'bottom')
                )
                ax.annotate(
                    astr,
                    xy=point,
                    xytext=(0, 0),
                    textcoords='offset points',
                    ha=apos[0],
                    va=apos[1],
                )
                ax.plot(
                    *point,
                    marker='o',
                    markersize=5,
                    color='red',
                    markeredgecolor='darkred',
                )

            # Draw tick lines
            linecolor = '#00000022'
            inf = 10000
            for y in ax.get_yticks():
                ax.add_line(mlines.Line2D([-inf, inf], [y, y], color=linecolor))
            for x in ax.get_xticks():
                ax.add_line(mlines.Line2D([x, x], [-inf, inf], color=linecolor))

        embed = discord_common.cf_color_embed(title='Rating/percentile relationship')
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief='Plot how hard the gitgud problems you solved were',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def howgud(self, ctx: GuildContext, *members: discord.Member) -> None:
        """Plot how many gitgud problems you have solved at each difficulty: the
        problem's rating minus yours when you took it on. Name up to 5 members
        to plot theirs instead.

        Examples:
            ;plot howgud
            ;plot howgud @alice @bob
        """
        assert isinstance(ctx.author, discord.Member)
        members = members or (ctx.author,)
        if len(members) > 5:
            raise GraphCogError('Please specify at most 5 gudgitters.')

        # shift the [-300, 300] gitgud range to center the text
        hist_bins = list(range(-300 - 50, 300 + 50 + 1, 100))
        deltas = [
            [x[0] for x in await self.bot.user_db.howgud(member.id)]
            for member in members
        ]
        if not any(deltas):
            raise GraphCogError(NO_GITGUD_MESSAGE)
        labels = [
            gc.StrWrap(f'{member.display_name}: {len(delta)}')
            for member, delta in zip(members, deltas, strict=False)
        ]

        def draw(fig: Figure, ax: Axes) -> None:
            ax.margins(x=0)
            ax.hist(deltas, bins=hist_bins, rwidth=1)
            ax.set_xlabel('Problem delta')
            ax.set_ylabel('Number solved')
            ax.legend(labels, prop=gc.fontprop)  # type: ignore[arg-type]  # StrWrap keeps a label that begins with _ shown

        embed = discord_common.cf_color_embed(title='Histogram of gudgitting')
        await gc.send_plot(ctx, draw, embed)

    @plot.command(
        brief="Plot this server's members by country, or their ratings by country",
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    @discord_common.once_at_a_time_in_server()
    async def country(self, ctx: GuildContext, *countries: str) -> None:
        """Plot how many of this server's members come from each country, as the
        Codeforces profiles they linked say. Name up to 8 countries to plot the
        ratings of their members instead.

        Examples:
            ;plot country
            ;plot country Poland "United Kingdom"
        """
        # An empty argument says nothing, and a country given twice is one.
        countries = tuple(
            dict.fromkeys(country.title() for country in countries if country)
        )
        max_countries = 8
        if len(countries) > max_countries:
            raise GraphCogError(f'At most {max_countries} countries may be specified.')

        users = await self.bot.user_db.get_cf_users_for_guild(ctx.guild.id)
        counter = collections.Counter(user.country for _, user in users if user.country)

        country_list: Sequence[str] = countries
        if not country_list:
            if not counter:
                raise GraphCogError(NO_COUNTRIES_MESSAGE)
            # list because seaborn complains for tuple.
            country_list, counts = map(list, zip(*counter.most_common(), strict=False))

            def draw(fig: Figure, ax: Axes) -> None:
                sns.barplot(x=country_list, y=counts, ax=ax)

                # Show counts on top of bars.
                for p in ax.patches:
                    assert isinstance(p, patches.Rectangle)
                    x = p.get_x() + p.get_width() / 2
                    y = p.get_y() + p.get_height() + 0.5
                    ax.text(
                        x,
                        y,
                        str(int(p.get_height())),
                        horizontalalignment='center',
                        color='#30304f',
                        fontsize='x-small',
                    )

                _rotate_x_labels(ax, 40)
                ax.tick_params(
                    axis='x',
                    bottom=True,
                    length=4,
                    color=ax.spines['bottom'].get_edgecolor(),
                )
                ax.set_xlabel('Country')
                ax.set_ylabel('Number of members')

            figsize: tuple[float, float] | None = (15, 5)
            embed = discord_common.cf_color_embed(
                title='Distribution of server members by country'
            )
        else:
            country_list = [c.title() for c in country_list]
            data = [
                [user.country, user.rating]
                for _, user in users
                if user.rating and user.country and user.country in country_list
            ]
            if not data:
                raise GraphCogError(
                    'No rated members from the specified countries are present.'
                )

            color_map = {
                rating: f'#{cf.rating2rank(rating).color_embed:06x}'
                for _, rating in data
            }
            df = pd.DataFrame(data, columns=['Country', 'Rating'])
            column_order = sorted(
                (c for c in country_list if counter[c]),
                key=lambda c: counter[c],
                reverse=True,
            )

            def draw(fig: Figure, ax: Axes) -> None:
                sns.swarmplot(
                    x='Country',
                    y='Rating',
                    hue='Rating',
                    data=df,
                    order=column_order,
                    palette=color_map,
                    ax=ax,
                )
                if len(column_order) > 5:
                    # Add ticks and rotate tick labels to avoid overlap.
                    _rotate_x_labels(ax, 30)
                    ax.tick_params(
                        axis='x',
                        bottom=True,
                        color=ax.spines['bottom'].get_edgecolor(),
                    )
                legend = ax.get_legend()
                if legend is not None:
                    legend.remove()
                ax.set_xlabel('Country')
                ax.set_ylabel('Rating')

            figsize = None
            embed = discord_common.cf_color_embed(
                title='Rating distribution of server members by country'
            )

        await gc.send_plot(ctx, draw, embed, figsize=figsize)

    @plot.command(
        brief="Plot a contest's rating changes against rank",
        usage='<contest_id> [handles...] [+server] [+zoom]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    @discord_common.once_at_a_time_in_server()
    async def visualrank(self, ctx: GuildContext, contest_id: int, *args: str) -> None:
        """Plot each user's rating change in a Codeforces contest against their
        rank, marking up to 20 handles you name. Add any of these:
        - `+server`: plot only this server's members and the handles you name
        - `+zoom`: zoom in on the handles you name

        Examples:
            ;plot visualrank 1950
            ;plot visualrank 1950 tourist +zoom
            ;plot visualrank 1950 +server
        """

        (in_server, zoom), remaining = cf_common.filter_flags(
            args,
            ['+server', '+zoom'],
        )
        handles: Sequence[str] = remaining
        handles = await cf_common.resolve_handles(
            ctx, self.converter, handles, mincnt=0, maxcnt=20
        )

        rating_changes = await cf.contest.ratingChanges(contest_id=contest_id)
        # Codeforces' handles ignore case; a stored or typed one may not match it.
        marked = {handle.lower() for handle in handles}
        if in_server:
            wanted = marked | {
                handle.lower()
                for _, handle in await self.bot.user_db.get_handles_for_guild(
                    ctx.guild.id
                )
            }
            rating_changes = [
                rating_change
                for rating_change in rating_changes
                if rating_change.handle.lower() in wanted
            ]

        if not rating_changes:
            raise GraphCogError(f'No rating changes for contest `{contest_id}`')

        users_to_mark = {}
        for rating_change in rating_changes:
            user_delta = rating_change.newRating - rating_change.oldRating
            if rating_change.handle.lower() in marked:
                users_to_mark[rating_change.handle] = (rating_change.rank, user_delta)

        ymargin = 50
        xmargin = 50
        if users_to_mark and zoom:
            xmin = min(point[0] for point in users_to_mark.values())
            xmax = max(point[0] for point in users_to_mark.values())
            ymin = min(point[1] for point in users_to_mark.values())
            ymax = max(point[1] for point in users_to_mark.values())
        else:
            ylim = 0
            if users_to_mark:
                ylim = max(abs(point[1]) for point in users_to_mark.values())
            ylim = max(ylim, 200)

            xmin = 0
            xmax = max(rating_change.rank for rating_change in rating_changes)
            ymin = -ylim
            ymax = ylim

        ranks = []
        delta = []
        color = []
        for rating_change in rating_changes:
            user_delta = rating_change.newRating - rating_change.oldRating

            if (
                xmin - xmargin <= rating_change.rank <= xmax + xmargin
                and ymin - ymargin <= user_delta <= ymax + ymargin
            ):
                ranks.append(rating_change.rank)
                delta.append(user_delta)
                rank_color = cf.rating2rank(rating_change.oldRating).color_graph
                assert rank_color is not None  # a rating always has a rank's colour
                color.append(rank_color)

        title = rating_changes[0].contestName

        mark_size = 2e4 / len(ranks)

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_title(title)
            ax.set_xlabel('Rank')
            ax.set_ylabel('Rating Changes')

            ax.set_xlim(xmin - xmargin, xmax + xmargin)
            ax.set_ylim(ymin - ymargin, ymax + ymargin)
            ax.scatter(ranks, delta, s=mark_size, c=color)

            for handle, point in users_to_mark.items():
                ax.annotate(
                    handle,
                    xy=point,
                    xytext=(0, 0),
                    textcoords='offset points',
                    ha='left',
                    va='bottom',
                    fontsize='large',
                )
                ax.plot(*point, marker='o', markersize=5, color='black')

        embed = discord_common.cf_color_embed(title=title)
        await gc.send_plot(ctx, draw, embed, figsize=(12, 8))

    @plot.command(
        brief='Plot how long you take to solve problems of each rating in contests',
        usage='[handles...] [+median] [+scatter] [s=3] [filters...]',
        with_app_command=False,
        cooldown_after_parsing=True,
    )
    @commands.cooldown(1, PLOT_COOLDOWN_SECONDS, commands.BucketType.user)
    async def speed(self, ctx: GuildContext, *args: str) -> None:
        """Plot how many minutes you take, on average, to solve problems of each
        rating in contests; name up to 5 handles to plot theirs instead. Each
        solve's time runs from your previous solve in the contest, or from its
        start. It takes the filters that /help plot lists, except `+practice`,
        and any of these:
        - `+median`: plot the median time instead of the average
        - `+scatter`: plot each solve too
        - `s=5`: make the points of each solve bigger, from 1 to 100; 3 by
          default

        Examples:
            ;plot speed
            ;plot speed tourist +median
            ;plot speed +scatter r>=1600
        """

        (add_scatter, use_median), remaining = cf_common.filter_flags(
            args, ['+scatter', '+median']
        )
        filt = cf_common.SubFilter()
        remaining = filt.parse(remaining)
        if 'PRACTICE' in filt.types:
            filt.types.remove(
                'PRACTICE'
            )  # can't estimate time for practice submissions

        handle_list: list[str] = []
        point_size = 3
        for arg in remaining:
            if arg[0:2] == 's=':
                point_size = _whole_number(arg, 's=', 1, MAX_POINT_SIZE)
            else:
                handle_list.append(arg)

        handles = await cf_common.resolve_handles(
            ctx, self.converter, handle_list or (ctx.author,)
        )
        resp = [await cf.user.status(handle=handle) for handle in handles]
        all_solved_subs = [filt.filter_subs(submissions) for submissions in resp]
        if not any(all_solved_subs):
            raise GraphCogError(NO_PROBLEMS_MESSAGE)

        max_time: float = 0  # for ylim
        # Each handle's average line, and its solves if +scatter.
        curves: list[tuple[list[int | None], list[float], list[list[float]]]] = []

        for submissions in all_solved_subs:
            scatter_points: list[list[float]] = []  # only matters if +scatter

            solved_by_contest: dict[int | None, list[tuple[int, int | None, str]]] = (
                collections.defaultdict(list)
            )
            for submission in submissions:
                # (solve_time, problem rating, problem index) for each solved problem
                solved_by_contest[submission.contestId].append(
                    (
                        submission.relativeTimeSeconds,
                        submission.problem.rating,
                        submission.problem.index,
                    )
                )

            time_by_rating: dict[int | None, list[float]] = collections.defaultdict(
                list
            )
            avg_by_rating: dict[int | None, float] = {}
            for events in solved_by_contest.values():
                sorted_events = sorted(events, key=lambda e: e[0])
                solved_subproblems: dict[str, float] = {}
                last_ac_time = 0

                for current_ac_time, rating, problem_index in sorted_events:
                    time_to_solve: float = current_ac_time - last_ac_time
                    last_ac_time = current_ac_time

                    # If there are subproblems, add total time for previous
                    # subproblems to current one
                    if len(problem_index) == 2 and problem_index[1].isdigit():
                        time_to_solve += solved_subproblems.get(problem_index[0], 0)
                        solved_subproblems[problem_index[0]] = time_to_solve

                    time_by_rating[rating].append(time_to_solve / 60)  # in minutes

            for rating in time_by_rating.keys():
                times = time_by_rating[rating]
                if use_median:
                    avg_by_rating[rating] = float(np.median(times))
                else:
                    avg_by_rating[rating] = sum(times) / len(times)

                if add_scatter:
                    for t in times:
                        scatter_points.append([float(rating or 0), t])
                        max_time = max(max_time, t)

            xs = sorted(avg_by_rating.keys(), key=lambda r: r if r is not None else 0)
            ys = [avg_by_rating[rating] for rating in xs]

            max_time = max(max_time, max(ys, default=0))
            curves.append((xs, ys, scatter_points))

        labels = [gc.StrWrap(handle) for handle in handles]

        def draw(fig: Figure, ax: Axes) -> None:
            ax.set_xlabel('Rating')
            ax.set_ylabel('Minutes spent')
            lines: list[mlines.Line2D] = []  # each handle's, for the legend
            for xs, ys, scatter_points in curves:
                # An unrated problem's time is a gap in the line, as before.
                xs_drawn = [math.nan if x is None else x for x in xs]
                (line,) = ax.plot(xs_drawn, ys)
                lines.append(line)
                # Filters that leave no solve leave nothing to scatter. The
                # points take their handle's colour, and the legend names only
                # the lines.
                if add_scatter and scatter_points:
                    point_ratings, point_times = zip(*scatter_points, strict=True)
                    ax.scatter(
                        point_ratings, point_times, s=point_size, color=line.get_color()
                    )
            ax.legend(lines, labels)  # type: ignore[arg-type]  # StrWrap keeps a label that begins with _ shown
            ax.set_ylim(0, max_time + 5)

            # make xticks divisible by 100
            ticks = ax.get_xticks()
            base = ticks[1] - ticks[0]
            ax.xaxis.set_major_locator(
                MultipleLocator(base=max(base // 100 * 100, 100))
            )

        title = (
            f'Plot of {"median" if use_median else "average"} time spent on a problem'
        )
        embed = discord_common.cf_color_embed(title=title)
        await gc.send_plot(ctx, draw, embed)

    @discord_common.send_error_if(
        GraphCogError, cf_common.ResolveHandleError, cf_common.FilterError
    )
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Graphs(bot))
