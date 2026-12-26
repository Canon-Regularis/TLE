import io
import logging
from collections.abc import Sequence
from pathlib import Path

import discord
import matplotlib
import matplotlib.font_manager

matplotlib.use('agg')  # Explicitly set the backend to avoid issues

from cycler import cycler
from matplotlib import pyplot as plt

from tle import constants
from tle.util import codeforces_api as cf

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


def get_current_figure_as_file() -> discord.File:
    buffer = io.BytesIO()
    plt.savefig(
        buffer,
        format='png',
        facecolor=plt.gca().get_facecolor(),
        bbox_inches='tight',
        pad_inches=0.25,
    )
    plt.close()
    buffer.seek(0)
    return discord.File(buffer, filename='plot.png')


def plot_rating_bg(ranks: Sequence[cf.Rank]) -> None:
    ymin, ymax = plt.gca().get_ylim()
    bgcolor = plt.gca().get_facecolor()
    for rank in ranks:
        plt.axhspan(
            rank.low,
            rank.high,
            facecolor=rank.color_graph,
            alpha=0.8,
            edgecolor=bgcolor,
            linewidth=0.5,
        )

    locs, labels = plt.xticks()
    for loc in locs:
        plt.axvline(loc, color=bgcolor, linewidth=0.5)
    plt.ylim(ymin, ymax)
