"""Standings, shared by the ranklist and rated virtual contests.

The Contests cog's ;ranklist and the RatedVc cog's standings of a rated
virtual contest build their pages here, and both cogs refuse a command with
ContestCogError. It lives in tle/util, as cogs don't import each other.
"""

import functools
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from discord.ext import commands

from tle.util import discord_common, markdown, paginator, ranklist as rl, table
from tle.util.cache import ContestNotFound
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

STANDINGS_PER_PAGE = 15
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
            for problem_result in standing.problemResults:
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
            for problem_result in standing.problemResults:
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
) -> list[tuple[str, None]]:
    pages = []
    handle_standings_chunks = paginator.chunkify(handle_standings, STANDINGS_PER_PAGE)
    num_chunks = len(handle_standings_chunks)
    delta_chunks: list[Sequence[Any] | None]
    if deltas:
        delta_chunks = list(paginator.chunkify(deltas, STANDINGS_PER_PAGE))
    else:
        delta_chunks = [None] * num_chunks

    get_table: Callable[..., tuple[str, str, list[str], list[list[Any]]]]
    if contest.type == 'CF':
        get_table = functools.partial(cf_or_ioi_table, mode='cf')
    elif contest.type == 'ICPC':
        get_table = icpc_table
    elif contest.type == 'IOI':
        get_table = functools.partial(cf_or_ioi_table, mode='ioi')
    else:
        raise AssertionError(f'Unexpected contest type {contest.type}')

    num_pages = 1
    for handle_standings_chunk, delta_chunk in zip(
        handle_standings_chunks, delta_chunks, strict=False
    ):
        header_style, body_style, header, body = get_table(
            problem_indices, handle_standings_chunk, delta_chunk
        )
        t = table.Table(table.Style(header=header_style, body=body_style))
        t += table.Header(*header)
        t += table.Line('\N{EM DASH}')
        for row in body:
            t += table.Data(*row)
        t += table.Line('\N{EM DASH}')
        page_num_footer = (
            f' # Page: {num_pages} / {num_chunks}' if num_chunks > 1 else ''
        )
        unlisted = any(
            standing.party.participantType == rl.UNLISTED
            for _, standing in handle_standings_chunk
        )
        note = f'{UNLISTED_NOTE}\n' if unlisted else ''

        # We use yaml to get nice colors in the ranklist.
        rows = markdown.code_block_text(str(t))
        content = f'```yaml\n{rows}\n{note}{page_num_footer}```'
        pages.append((content, None))
        num_pages += 1

    return pages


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
) -> list[tuple[str, None]]:
    """The pages of ``rows``; the handles, in lower case, in ``left`` are
    marked as having left the rated virtual contest.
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
    return make_pages(contest, problem_indices, shown, deltas)
