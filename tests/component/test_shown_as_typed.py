"""Text that members and other sites supply shows as typed wherever it goes:
names in replies and tables, typed arguments in errors, plot labels, KCPC
posts and the log channel.

Each test sends the hostile texts of tests/unit/test_markdown.py through one
of those places, and reads the result with that file's model of Discord.
"""

import re
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest
from discord.ext import commands
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from tests.unit.test_markdown import HOSTILE, shown, shown_as_block, shown_as_code
from tle.cogs import handles, logging as log_cog
from tle.kcpc.features.workshops.reminders import WorkshopOccurrence, workshop_details
from tle.util import ansi, graph_common as gc
from tle.util.discord_common import input_error_text

# What fits one line and a table's name column.
ONE_LINE = [text for text in HOSTILE if '\n' not in text]
SHORT = [text for text in ONE_LINE if len(text) <= handles._NAME_MAX_LEN]


@pytest.mark.parametrize('name', SHORT)
def test_a_name_in_a_table_shows_as_typed(name: str) -> None:
    member = MagicMock(spec=discord.Member, display_name=name)

    ((_, embed),) = handles._make_pages([(member, 'tourist', 1500)], 'Handles')

    assert embed.description is not None
    language, rows = shown_as_block(embed.description)
    assert language == 'ansi'
    assert name in rows


@pytest.mark.parametrize('handle', ONE_LINE)
def test_a_linked_handle_shows_as_typed(handle: str) -> None:
    line = handles._linked_handle_line('AtCoder', handle, 'https://e.com/u (1)')

    found = re.fullmatch(r'\*\*AtCoder:\*\* \[(.*)\]\((\S+)\)', line)
    assert found is not None
    assert shown(found[1]) == handle


@pytest.mark.parametrize('typed', ONE_LINE)
@pytest.mark.parametrize(
    ('error_type', 'before', 'after'),
    [
        (commands.MemberNotFound, 'No member of this server is called ', '.'),
        (commands.RoleNotFound, "I can't find the role ", ' here.'),
        (commands.ChannelNotFound, "I can't find the channel ", ' here.'),
        (commands.BadBoolArgument, 'Use yes or no, not ', '.'),
    ],
)
def test_a_mistyped_argument_shows_as_typed(
    typed: str, error_type: Any, before: str, after: str
) -> None:
    text = input_error_text(error_type(typed))

    assert text.startswith(before) and text.endswith(after)
    shown_text = shown_as_code(text[len(before) : -len(after)])
    assert shown_text == (typed if len(typed) <= 50 else f'{typed[:49]}…')


@pytest.mark.parametrize('label', [*ONE_LINE, r'$\notacommand$', '$a$ costs $5'])
def test_a_plot_label_is_drawn_as_typed(label: str) -> None:
    # Read as mathematics, an unknown command would fail the drawing.
    texts: list[str] = []

    def draw(fig: Figure, ax: Axes) -> None:
        ax.plot([1, 2], [1, 2])
        ax.set_title(label)
        legend = ax.legend([gc.StrWrap(label)])
        texts.append(legend.get_texts()[0].get_text())

    gc.render(draw)

    assert texts == [label]


@pytest.mark.parametrize('text', ONE_LINE)
def test_a_luma_location_shows_as_typed(text: str) -> None:
    workshop = WorkshopOccurrence(
        subject='event',
        subject_id='1',
        title=text,
        start=datetime(2026, 12, 1, 18, tzinfo=timezone.utc),
        end=None,
        url=None,
        revision=1,
        location=text,
    )

    *_, where = workshop_details(workshop).split('\n')

    assert where.startswith('**Where:** ')
    assert shown(where.removeprefix('**Where:** ')) == text


@pytest.mark.parametrize('text', HOSTILE)
def test_a_log_record_shows_as_typed(text: str) -> None:
    language, body = shown_as_block(log_cog._block(text, ansi.ANSI_RED))

    assert language == 'ansi'
    assert body == f'{ansi.ANSI_RED}{text}{ansi.RESET}'
