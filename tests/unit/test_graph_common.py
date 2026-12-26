"""Tests for the font of member names in plots (tle.util.graph_common)."""

import asyncio
import logging
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import PIL.Image
import discord
import matplotlib
import matplotlib.font_manager
import pytest
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.waiting import until_set
from tle import constants
from tle.util import graph_common as gc


def bundled_font() -> Path:
    """A font file matplotlib comes with, so there on every machine."""
    return Path(matplotlib.font_manager.findfont('DejaVu Sans'))


def test_a_font_that_is_there_is_used() -> None:
    font = bundled_font()

    assert Path(gc.cjk_fontprop(font).get_file() or '') == font


def test_a_missing_font_gives_matplotlib_s_default(tmp_path: Path) -> None:
    prop = gc.cjk_fontprop(tmp_path / 'NotoSansCJK-Regular.ttc')

    assert prop.get_file() is None
    assert prop == matplotlib.font_manager.FontProperties()


@pytest.mark.parametrize('there', [True, False], ids=['font there', 'font missing'])
def test_a_legend_in_the_font_is_drawn_whether_or_not_it_is_there(
    tmp_path: Path, there: bool
) -> None:
    path = bundled_font() if there else tmp_path / 'NotoSansCJK-Regular.ttc'

    def draw(fig: Figure, ax: Axes) -> None:
        ax.plot([1, 2], [3, 4])
        ax.legend([gc.StrWrap('Alice: 3')], prop=gc.cjk_fontprop(path))

    file = gc.render(draw)

    assert file.fp.read(8) == b'\x89PNG\r\n\x1a\n'


def test_the_font_of_plots_draws_on_this_machine() -> None:
    # The CJK font where it is installed, the default font where not.
    def draw(fig: Figure, ax: Axes) -> None:
        ax.plot([1, 2], [3, 4])
        ax.legend([gc.StrWrap('Alice: 3')], prop=gc.fontprop)

    gc.render(draw)


def test_the_font_of_plots_is_the_noto_font() -> None:
    assert constants.NOTO_SANS_CJK_REGULAR_FONT_PATH.name == 'NotoSansCJK-Regular.ttc'
    if constants.NOTO_SANS_CJK_REGULAR_FONT_PATH.is_file():
        assert Path(gc.fontprop.get_file() or '') == (
            constants.NOTO_SANS_CJK_REGULAR_FONT_PATH
        )
    else:
        assert gc.fontprop.get_file() is None


def test_a_missing_font_is_warned_of(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / 'NotoSansCJK-Regular.ttc'

    with caplog.at_level(logging.WARNING):
        gc.warn_of_missing_cjk_font(missing)

    assert [record.getMessage() for record in caplog.records] == [
        f'{missing} is missing, so the plots of gitgud, duel and rated virtual '
        'contest ratings show names in Chinese, Japanese or Korean as boxes. '
        'Install fonts-noto-cjk, or put NotoSansCJK-Regular.ttc there.'
    ]
    assert caplog.records[0].levelno == logging.WARNING


def test_a_font_that_is_there_is_not_warned_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        gc.warn_of_missing_cjk_font(bundled_font())

    assert caplog.records == []


def test_the_warning_is_of_the_font_of_plots(
    caplog: pytest.LogCaptureFixture,
) -> None:
    there = constants.NOTO_SANS_CJK_REGULAR_FONT_PATH.is_file()

    with caplog.at_level(logging.WARNING):
        gc.warn_of_missing_cjk_font()

    assert len(caplog.records) == (0 if there else 1)


# Plots are drawn one at a time, in a thread of their own


def test_a_plot_is_a_png_on_the_background_of_its_axes() -> None:
    def draw(fig: Figure, ax: Axes) -> None:
        ax.set_facecolor('#123456')
        ax.plot([1, 2], [3, 4])

    file = gc.render(draw)

    image = PIL.Image.open(file.fp)
    assert image.format == 'PNG'
    # The corner is outside the axes, in the padding round them.
    assert image.convert('RGB').getpixel((0, 0)) == (0x12, 0x34, 0x56)
    assert file.filename == 'plot.png'


def test_a_plot_is_trimmed_to_what_it_draws_with_a_margin() -> None:
    dpis: list[float] = []

    def draw(fig: Figure, ax: Axes) -> None:
        # Axes 1 by 0.5 inches, alone in the middle of the figure.
        ax.set_position((0.375, 0.375, 0.25, 0.25))
        ax.set_xticks([])
        ax.set_yticks([])
        dpis.append(fig.dpi)

    file = gc.render(draw, (4.0, 2.0))

    (dpi,) = dpis
    width, height = PIL.Image.open(file.fp).size
    # A quarter of an inch round them.
    assert abs(width - 1.5 * dpi) <= 3
    assert abs(height - 1.0 * dpi) <= 3


@pytest.mark.parametrize('figsize', [None, (15.0, 5.0)], ids=['default', 'wide'])
def test_a_plot_is_drawn_on_a_figure_of_its_size(
    figsize: tuple[float, float] | None,
) -> None:
    sizes: list[tuple[float, ...]] = []

    def draw(fig: Figure, ax: Axes) -> None:
        sizes.append(tuple(fig.get_size_inches()))
        assert fig.axes == [ax]

    gc.render(draw, figsize)

    expected = figsize or tuple(matplotlib.rcParams['figure.figsize'])
    assert sizes == [expected]


def test_each_plot_is_a_figure_of_its_own() -> None:
    figures: list[Figure] = []

    def draw(fig: Figure, ax: Axes) -> None:
        figures.append(fig)
        assert len(ax.lines) == 0
        ax.plot([1, 2], [3, 4])

    gc.render(draw)
    gc.render(draw)

    assert figures[0] is not figures[1]


def plot_context() -> MagicMock:
    ctx = MagicMock()
    ctx.author = MagicMock(spec=discord.Member)
    ctx.author.__str__.return_value = 'alice'
    ctx.author.display_avatar.url = 'https://cdn.discordapp.com/avatar.png'
    ctx.send = AsyncMock()
    return ctx


async def test_a_plot_is_drawn_in_the_plot_thread_and_sent_signed() -> None:
    threads: list[str] = []

    def draw(fig: Figure, ax: Axes) -> None:
        threads.append(threading.current_thread().name)
        ax.plot([1, 2], [3, 4])

    ctx = plot_context()
    embed = discord.Embed(title='A plot')

    await gc.send_plot(ctx, draw, embed)

    (thread,) = threads
    assert thread.startswith('plot')
    assert thread != threading.main_thread().name
    ctx.send.assert_awaited_once()
    assert ctx.send.await_args is not None
    sent = ctx.send.await_args.kwargs
    assert sent['embed'] is embed
    assert sent['file'].filename == 'plot.png'
    assert embed.image.url == 'attachment://plot.png'
    assert embed.footer.text == 'Requested by alice'


async def test_plots_are_drawn_one_at_a_time() -> None:
    first_drawing, second_drawing = threading.Event(), threading.Event()
    go_on = threading.Event()

    def first(fig: Figure, ax: Axes) -> None:
        first_drawing.set()
        assert go_on.wait(10)

    def second(fig: Figure, ax: Axes) -> None:
        second_drawing.set()

    both = asyncio.gather(
        gc.send_plot(plot_context(), first, discord.Embed()),
        gc.send_plot(plot_context(), second, discord.Embed()),
    )
    try:
        await until_set(first_drawing, both)
        # The second waits for the first, however long it takes.
        assert not second_drawing.wait(0.3)
    finally:  # else the plot thread stays held after a failure
        go_on.set()
    await both

    assert second_drawing.is_set()
    assert gc._PLOT_EXECUTOR._max_workers == 1
