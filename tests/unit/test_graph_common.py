"""Tests for the font of member names in plots (tle.util.graph_common)."""

import logging
from collections.abc import Iterator
from pathlib import Path

import matplotlib.font_manager
import pytest
from matplotlib import pyplot as plt

from tle import constants
from tle.util import graph_common as gc


@pytest.fixture(autouse=True)
def no_figures() -> Iterator[None]:
    yield
    plt.close('all')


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
    plt.plot([1, 2], [3, 4])
    plt.legend([gc.StrWrap('Alice: 3')], prop=gc.cjk_fontprop(path))

    file = gc.get_current_figure_as_file()

    assert file.fp.read(8) == b'\x89PNG\r\n\x1a\n'


def test_the_font_of_plots_draws_on_this_machine() -> None:
    # The CJK font where it is installed, the default font where not.
    plt.plot([1, 2], [3, 4])
    plt.legend([gc.StrWrap('Alice: 3')], prop=gc.fontprop)

    gc.get_current_figure_as_file()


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
