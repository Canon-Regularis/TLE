"""Standings, shared by the ranklist and rated virtual contests.

The Contests cog's ;ranklist and the RatedVc cog's standings of a rated
virtual contest build their pages here, and both cogs refuse a command with
ContestCogError. It lives in tle/util, as cogs don't import each other.
"""

import functools
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple

from discord.ext import commands

from tle.util import discord_common, markdown, ranklist as rl, table
from tle.util.cache import ContestNotFound
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

# The most rows a page of standings holds; fewer where they don't fit.
STANDINGS_PER_PAGE = 15
# Under a page of standings too wide for even one row with every problem: it
# shows points alone. Its names are cut to NAME_LIMIT if even that doesn't fit,
# as a team's name may be long.
PROBLEMS_LEFT_OUT_NOTE = '# Problem columns left out: too many to fit'
NAME_LIMIT = 40
# Under a page of standings that shows a member whom the public standings
# leave out, as a comment in the page's yaml.
UNLISTED_NOTE = (
    "# * Not in Codeforces' public standings: official rank and rating change only"
)
# Beside the handle of a member who left a rated virtual contest late.
LEFT_MARK = ' (left)'
# The marks after a handle in standings: a virtual contestant, and a member
# whom the public standings leave out.
PARTY_MARKS = {'VIRTUAL': '#', rl.UNLISTED: '*'}


class ContestCogError(commands.CommandError):
    pass


class StandingsPage(NamedTuple):
    """A page of standings, as the text of a yaml code block, and how many
    rows it holds.
    """

    content: str
    rows: int


def cf_or_ioi_table(
    problem_indices: Sequence[str],
    handle_standings: Sequence[tuple[str, Any]],
    deltas: Sequence[int | None] | None = None,
    *,
    mode: str,
) -> tuple[str, str, list[str], list[list[Any]]]:
    assert mode in ('cf', 'ioi')

    def maybe_int(value: Any) -> Any:
        return int(value) if mode == 'cf' else value

    header_style = '{:>} {:<}    {:^}  ' + '  '.join(['{:^}'] * len(problem_indices))
    body_style = '{:>} {:<}    {:>}  ' + '  '.join(['{:>}'] * len(problem_indices))
    header = ['#', 'Handle', '='] + list(problem_indices)
    if deltas:
        header_style += '  {:^}'
        body_style += '  {:>}'
        header += ['\N{INCREMENT}']

    body = []
    for handle, standing in handle_standings:
        mark = PARTY_MARKS.get(standing.party.participantType, '')
        tokens = [standing.rank, handle + ':' + mark]
        if standing.party.participantType != rl.UNLISTED:
            tokens.append(maybe_int(standing.points))
            # Only the problems shown: none on a page that leaves them out.
            for problem_result in standing.problemResults[: len(problem_indices)]:
                score = ''
                if problem_result.points:
                    score = str(maybe_int(problem_result.points))
                tokens.append(score)
        # An unlisted row has no results, and table.Table needs every cell.
        tokens += [''] * (3 + len(problem_indices) - len(tokens))
        body.append(tokens)

    if deltas:
        for tokens, delta in zip(body, deltas, strict=False):
            tokens.append('' if delta is None else f'{delta:+}')
    return header_style, body_style, header, body


def icpc_table(
    problem_indices: Sequence[str],
    handle_standings: Sequence[tuple[str, Any]],
    deltas: Sequence[int | None] | None = None,
) -> tuple[str, str, list[str], list[list[Any]]]:
    header_style = '{:>} {:<}    {:^}  {:^}  ' + '  '.join(
        ['{:^}'] * len(problem_indices)
    )
    body_style = '{:>} {:<}    {:>}  {:>}  ' + '  '.join(
        ['{:<}'] * len(problem_indices)
    )
    header = ['#', 'Handle', '=', '-'] + list(problem_indices)
    if deltas:
        header_style += '  {:^}'
        body_style += '  {:>}'
        header += ['\N{INCREMENT}']

    body = []
    for handle, standing in handle_standings:
        mark = PARTY_MARKS.get(standing.party.participantType, '')
        tokens = [standing.rank, handle + ':' + mark]
        if standing.party.participantType != rl.UNLISTED:
            tokens += [int(standing.points), int(standing.penalty)]
            # Only the problems shown: none on a page that leaves them out.
            for problem_result in standing.problemResults[: len(problem_indices)]:
                score = '+' if problem_result.points else ''
                if problem_result.rejectedAttemptCount:
                    penalty = str(problem_result.rejectedAttemptCount)
                    if problem_result.points:
                        score += penalty
                    else:
                        score = '-' + penalty
                tokens.append(score)
        # An unlisted row has no results, and table.Table needs every cell.
        tokens += [''] * (4 + len(problem_indices) - len(tokens))
        body.append(tokens)

    if deltas:
        for tokens, delta in zip(body, deltas, strict=False):
            tokens.append('' if delta is None else f'{delta:+}')
    return header_style, body_style, header, body


def make_pages(
    contest: Any,
    problem_indices: list[str],
    handle_standings: list[tuple[str, Any]],
    deltas: list[int | None] | None = None,
    *,
    limit: int = discord_common.MESSAGE_LIMIT,
) -> list[StandingsPage]:
    """The pages of ``handle_standings``, each at most ``limit`` characters:
    as many rows as fit, up to STANDINGS_PER_PAGE. A page where even one row
    with every problem doesn't fit leaves the problem columns out, and cuts
    its names to NAME_LIMIT if that still doesn't fit.
    """
    get_table: Callable[..., tuple[str, str, list[str], list[list[Any]]]]
    if contest.type == 'CF':
        get_table = functools.partial(cf_or_ioi_table, mode='cf')
    elif contest.type == 'ICPC':
        get_table = icpc_table
    elif contest.type == 'IOI':
        get_table = functools.partial(cf_or_ioi_table, mode='ioi')
    else:
        raise AssertionError(f'Unexpected contest type {contest.type}')

    def render(
        start: int,
        count: int,
        footer: str,
        *,
        columns: bool = True,
        names: int | None = None,
    ) -> str:
        chunk = handle_standings[start : start + count]
        if names is not None:
            chunk = [(discord_common.fit(handle, names), row) for handle, row in chunk]
        delta_chunk = deltas[start : start + count] if deltas else None
        indices = problem_indices if columns else []
        header_style, body_style, header, body = get_table(indices, chunk, delta_chunk)
        t = table.Table(table.Style(header=header_style, body=body_style))
        t += table.Header(*header)
        t += table.Line('\N{EM DASH}')
        for row in body:
            t += table.Data(*row)
        t += table.Line('\N{EM DASH}')
        notes = []
        if any(standing.party.participantType == rl.UNLISTED for _, standing in chunk):
            notes.append(UNLISTED_NOTE)
        if indices != problem_indices:
            notes.append(PROBLEMS_LEFT_OUT_NOTE)
        note = ''.join(f'{line}\n' for line in notes)
        # We use yaml to get nice colors in the ranklist.
        rows = markdown.code_block_text(str(t))
        return f'```yaml\n{rows}\n{note}{footer}```'

    def footer(page: int, pages: int) -> str:
        return f' # Page: {page} / {pages}' if pages > 1 else ''

    # The ways to draw a page, the first that fits one row taken.
    shapes: list[dict[str, Any]] = [
        {},
        {'columns': False},
        {'columns': False, 'names': NAME_LIMIT},
    ]
    total = len(handle_standings)

    def fits(start: int, count: int, end: str, shape: dict[str, Any]) -> bool:
        return len(render(start, count, end, **shape)) <= limit

    def most_rows(start: int, end: str, shape: dict[str, Any], guess: int) -> int:
        """The most rows from ``start`` that fit drawn as ``shape``, or 0 if
        not even one does. A page only gets longer as rows are added, and
        pages are much alike, so the search starts from ``guess``, the rows
        of the page before: most pages take one render, as they always did.
        """
        most = min(STANDINGS_PER_PAGE, total - start)
        rows = max(1, min(guess, most))
        if fits(start, rows, end, shape):
            while rows < most and fits(start, rows + 1, end, shape):
                rows += 1
            return rows
        # Fewer than the guess: none at all is found in one render, which
        # matters for a shape too wide for any row, tried first on every page.
        if rows == 1 or not fits(start, 1, end, shape):
            return 0
        low, high = 1, rows - 1
        while low < high:
            middle = (low + high + 1) // 2
            if fits(start, middle, end, shape):
                low = middle
            else:
                high = middle - 1
        return low

    def layout(start: int, end: str, guess: int) -> _Layout:
        """The page from ``start``, with ``end`` as its footer, drawn the first
        way that fits a row.
        """
        for shape in shapes:
            rows = most_rows(start, end, shape, guess)
            if rows:
                return _Layout(start, rows, shape)
        return _Layout(start, 1, shapes[-1])

    def pack(pages: int) -> list[_Layout]:
        """The pages, each measured with its footer as one of ``pages``."""
        layouts: list[_Layout] = []
        start = 0
        while start < total:
            end = footer(len(layouts) + 1, pages)
            guess = layouts[-1].rows if layouts else STANDINGS_PER_PAGE
            layouts.append(layout(start, end, guess))
            start += layouts[-1].rows
        return layouts

    # Each page is measured with its own footer, which needs how many pages
    # there are: first the fewest there can be, then as many as packing gave.
    # Pages measured as one of more pages than there turn out to be keep
    # footers no wider than measured, so packing stops once it gives no more
    # pages than it was measured with. It always stops: the count only grows,
    # and there are never more pages than rows.
    pages = -(-total // STANDINGS_PER_PAGE)
    layouts = pack(pages)
    while len(layouts) > pages:
        pages = len(layouts)
        layouts = pack(pages)

    return [
        StandingsPage(
            render(page.start, page.rows, footer(number, len(layouts)), **page.shape),
            page.rows,
        )
        for number, page in enumerate(layouts, 1)
    ]


class _Layout(NamedTuple):
    """Where a page of standings starts, its number of rows, and how it is
    drawn.
    """

    start: int
    rows: int
    shape: dict[str, Any]


def get_contest(bot: 'TLEBot', ctx: GuildContext, contest_id: int) -> Any:
    """The contest ``contest_id`` in the bot's Codeforces contest list.

    If the list has no such contest, ``ContestNotFound``, and the use that
    the cooldown of ``ctx``'s command counted is given back.
    """
    try:
        return bot.cf_cache.contest_cache.get_contest(contest_id)
    except ContestNotFound:
        discord_common.undo_cooldown(ctx)
        raise


def standing_rows(
    ranklist: Any, handles: list[str], *, virtual_only: bool
) -> list[tuple[str, Any]]:
    """The rows of ``handles`` in ``ranklist``, each with its handle as the
    ranklist spells it; with ``virtual_only``, virtual participations only.
    """
    rows = []
    for handle in handles:
        try:
            standing = ranklist.get_standing_row(handle)
        except rl.HandleNotPresentError:
            continue
        # Database has correct handle ignoring case, update to it
        handle = rl.Ranklist.get_ranklist_lookup_key(standing)
        if virtual_only and standing.party.participantType != 'VIRTUAL':
            continue
        rows.append((handle, standing))
    # By rank, and a better score first among equal ranks, such as an
    # unrated row's and the rated row below it in an Educational round.
    rows.sort(key=lambda data: (data[1].rank, -data[1].points, data[1].penalty))
    return rows


def standings_pages(
    contest: Any,
    ranklist: Any,
    rows: list[tuple[str, Any]],
    *,
    left: frozenset[str] = frozenset(),
    limit: int = discord_common.MESSAGE_LIMIT,
) -> list[StandingsPage]:
    """The pages of ``rows``, each at most ``limit`` characters; the
    handles, in lower case, in ``left`` are marked as having left the rated
    virtual contest.
    """
    if not rows:
        return []
    deltas = None
    if ranklist.is_rated:
        deltas = [ranklist.get_delta(handle) for handle, _ in rows]
    # Marked only once the changes are looked up, by the handle itself.
    shown = [
        (handle + LEFT_MARK if handle.lower() in left else handle, row)
        for handle, row in rows
    ]
    problem_indices = [problem.index for problem in ranklist.problems]
    return make_pages(contest, problem_indices, shown, deltas, limit=limit)
