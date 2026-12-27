import asyncio
import io
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import discord
import matplotlib
import matplotlib.font_manager

matplotlib.use('agg')  # Explicitly set the backend to avoid issues

from cycler import cycler
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tle import constants
from tle.util import codeforces_api as cf, discord_common

# Labels hold names and handles as typed: a $ in one is text, not mathematics.
matplotlib.rcParams['text.parse_math'] = False

rating_color_cycler = cycler(
    'color', ['#5d4dff', '#009ccc', '#00ba6a', '#b99d27', '#cb2aff']
)

logger = logging.getLogger(__name__)


def cjk_fontprop(path: Path) -> matplotlib.font_manager.FontProperties:
    """The font at ``path``, which has Chinese, Japanese and Korean letters,
    or matplotlib's default font if there is no such file: a plot drawn with a
    missing font fails.
    """
    if path.is_file():
        return matplotlib.font_manager.FontProperties(fname=path)
    return matplotlib.font_manager.FontProperties()


# For legends of member names, which may be in any script. The Docker image
# installs the font; a bot run without Docker may not have it.
fontprop = cjk_fontprop(constants.NOTO_SANS_CJK_REGULAR_FONT_PATH)


def warn_of_missing_cjk_font(
    path: Path = constants.NOTO_SANS_CJK_REGULAR_FONT_PATH,
) -> None:
    """Warn if the font of member names in plots is missing. Logged once the
    log channel is listening.
    """
    if not path.is_file():
        logger.warning(
            f'{path} is missing, so the plots of gitgud, duel and rated virtual '
            'contest ratings show names in Chinese, Japanese or Korean as '
            'boxes. Install fonts-noto-cjk, or put NotoSansCJK-Regular.ttc '
            'there.'
        )


# String wrapper to avoid the underscore behavior in legends
#
# In legends, matplotlib ignores labels that begin with _
# https://matplotlib.org/api/pyplot_api.html#matplotlib.pyplot.legend
# However, this check is only done for actual string objects.
class StrWrap:
    def __init__(self, s: str) -> None:
        self.string = s

    def __str__(self) -> str:
        return self.string


# What draws a plot: on the figure, and on the axes made for it.
Draw = Callable[[Figure, Axes], None]

# Plots are drawn here, one at a time, off the event loop: a big one takes
# seconds. Each is a Figure of its own, never pyplot's global one; one thread
# keeps any state matplotlib or seaborn share out of reach of a second plot.
_PLOT_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='plot')


def render(draw: Draw, figsize: tuple[float, float] | None = None) -> discord.File:
    """The PNG of a figure of ``figsize`` (the default size if None) that
    ``draw`` draws on, its background that of its axes.
    """
    fig = Figure(figsize=figsize)
    ax = fig.subplots()
    draw(fig, ax)
    buffer = io.BytesIO()
    fig.savefig(
        buffer,
        format='png',
        facecolor=ax.get_facecolor(),
        bbox_inches='tight',
        pad_inches=0.25,
    )
    buffer.seek(0)
    return discord.File(buffer, filename='plot.png')


async def send_plot(
    ctx: commands.Context,
    draw: Draw,
    embed: discord.Embed,
    *,
    figsize: tuple[float, float] | None = None,
) -> None:
    """Draw a plot with ``draw`` in the plot thread, then send it in
    ``embed``, signed with who asked for it.
    """
    loop = asyncio.get_running_loop()
    file = await loop.run_in_executor(_PLOT_EXECUTOR, render, draw, figsize)
    discord_common.attach_image(embed, file)
    discord_common.set_author_footer(embed, ctx.author)
    await ctx.send(embed=embed, file=file)


def plot_rating_bg(ax: Axes, ranks: Sequence[cf.Rank]) -> None:
    """Colour the bands of ``ranks`` behind what ``ax`` holds, with a grid
    line at each date or number below it.
    """
    ymin, ymax = ax.get_ylim()
    bgcolor = ax.get_facecolor()
    for rank in ranks:
        if rank.low is None or rank.high is None:
            continue  # unrated: no band
        ax.axhspan(
            rank.low,
            rank.high,
            facecolor=rank.color_graph,
            alpha=0.8,
            edgecolor=bgcolor,
            linewidth=0.5,
        )

    for loc in ax.get_xticks():
        ax.axvline(loc, color=bgcolor, linewidth=0.5)
    ax.set_ylim(ymin, ymax)
