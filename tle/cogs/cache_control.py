import functools
import time
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from discord import app_commands
from discord.ext import commands

# codeforces_common first: it brings the cache in, which imports it back.
from tle.util import (  # noqa: F401
    codeforces_api as cf,
    codeforces_common,
    discord_common,
    hybrid,
)
from tle.util.cache import CacheError
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot

# The replies when the contest given isn't one that the commands can fetch.
NOT_A_RATING_CHANGES_MODE = 'Give a contest ID, `all` or `missing`.'
NOT_A_PROBLEMSETS_MODE = 'Give a contest ID or `all`.'
UNKNOWN_CONTEST_TEXT = (
    "No contest in the bot's Codeforces contest list has that ID. If the "
    'contest is new, reload the list with `;cache contests` first.'
)
# What ;cache problemsets all says when it is done: how many problems were new
# or had changed, and so were saved.
PROBLEMSETS_SAVED_TEXT = 'Done, saved {count} new or changed problems'
PROBLEMSETS_SAVED_ONE_TEXT = 'Done, saved 1 new or changed problem'
# What ;cache problemsets all adds when Codeforces didn't give the problems
# of some contests, naming at most FAILED_CONTESTS_SHOWN of them.
PROBLEMSETS_FAILED_TEXT = (
    "Codeforces didn't give the problems of {count} contests, so the bot still "
    'lacks them: {ids}.'
)
PROBLEMSETS_FAILED_ONE_TEXT = (
    "Codeforces didn't give the problems of contest {id}, so the bot still lacks them."
)
FAILED_CONTESTS_SHOWN = 20


def problemsets_failed_text(contest_ids: list[int]) -> str:
    """What ;cache problemsets all says of the contests in ``contest_ids``,
    whose problems Codeforces didn't give.
    """
    if len(contest_ids) == 1:
        return PROBLEMSETS_FAILED_ONE_TEXT.format(id=contest_ids[0])
    ids = ', '.join(map(str, contest_ids[:FAILED_CONTESTS_SHOWN]))
    if len(contest_ids) > FAILED_CONTESTS_SHOWN:
        ids += f' and {len(contest_ids) - FAILED_CONTESTS_SHOWN} more'
    return PROBLEMSETS_FAILED_TEXT.format(count=len(contest_ids), ids=ids)


def timed_command(
    coro: Callable[..., Coroutine[Any, Any, None]],
) -> Callable[..., Coroutine[Any, Any, None]]:
    """A cache command, timed. Its requests to Codeforces wait their turn: it is
    the owner's, and refused part way, it would leave contests out, or count
    them as failed when Codeforces wasn't asked.
    """

    @functools.wraps(coro)
    async def wrapper(cog: commands.Cog, ctx: GuildContext, *args: Any) -> None:
        await ctx.send('Running...')
        begin = time.time()
        with cf.waiting_its_turn():
            await coro(cog, ctx, *args)
        elapsed = time.time() - begin
        await ctx.send(f'Completed in {elapsed:.2f} seconds')

    return wrapper


class CacheControl(commands.Cog):
    """Commands that update the bot's Codeforces caches now, for the bot owner.

    Every server shares the caches.
    """

    def __init__(self, bot: 'TLEBot') -> None:
        self.bot = bot

    def _contest_id(self, text: str, not_a_number: str) -> int:
        """The id of the contest in the bot's contest list that ``text`` names.

        ``BadArgument`` with ``not_a_number`` if ``text`` isn't a number, and
        with ``UNKNOWN_CONTEST_TEXT`` if no contest in the list has that id.
        """
        try:
            contest_id = int(text)
        except ValueError:
            raise commands.BadArgument(not_a_number)
        if contest_id not in self.bot.cf_cache.contest_cache.contest_by_id:
            raise commands.BadArgument(UNKNOWN_CONTEST_TEXT)
        return contest_id

    @hybrid.group(brief='Show the Codeforces cache commands', fallback='show')
    async def cache(self, ctx: GuildContext) -> None:
        """Update the bot's copies of Codeforces data now, instead of at their
        next scheduled update. Every server shares them.
        """
        await ctx.send_help('cache')

    @cache.command(brief='Reload the Codeforces contest list')
    @timed_command
    async def contests(self, ctx: GuildContext) -> None:
        """Reload the list of Codeforces contests now. The bot otherwise reloads
        it every 30 minutes, and more often around contests.
        """
        await self.bot.cf_cache.contest_cache.reload_now()

    @cache.command(brief='Reload the Codeforces problem list')
    @timed_command
    async def problems(self, ctx: GuildContext) -> None:
        """Reload the list of Codeforces problems now, with their ratings and
        tags. The bot otherwise reloads it every 6 hours.
        """
        await self.bot.cf_cache.problem_cache.reload_now()

    @cache.command(brief='Fetch the rating changes of Codeforces contests')
    @app_commands.describe(
        contest_id='A contest ID, all, or missing for the contests not fetched yet '
        '(the default)'
    )
    @timed_command
    async def ratingchanges(
        self, ctx: GuildContext, contest_id: str = 'missing'
    ) -> None:
        """Fetch the rating changes of finished Codeforces contests, then update
        the ratings the bot keeps for handles. By default, or with `missing`,
        it fetches the contests not fetched yet. `all` fetches every contest
        again, and a contest ID fetches that contest again.

        Examples:
            ;cache ratingchanges
            ;cache ratingchanges all
            ;cache ratingchanges 1950
        """
        if contest_id not in ('all', 'missing'):
            contest_id_int = self._contest_id(contest_id, NOT_A_RATING_CHANGES_MODE)
            count = await self.bot.cf_cache.rating_changes_cache.fetch_contest(
                contest_id_int
            )
        elif contest_id == 'all':
            await ctx.send('This will take a while')
            count = await self.bot.cf_cache.rating_changes_cache.fetch_all_contests()
        else:
            await ctx.send('This may take a while')
            count = (
                await self.bot.cf_cache.rating_changes_cache.fetch_missing_contests()
            )
        await ctx.send(f'Done, fetched {count} changes and recached handle ratings')

    @cache.command(brief='Fetch the problems of Codeforces contests')
    @app_commands.describe(
        contest_id='A contest ID, or all for every finished contest that the bot lacks'
    )
    @timed_command
    async def problemsets(self, ctx: GuildContext, contest_id: str) -> None:
        """Fetch the problems of one Codeforces contest again, or with `all`
        those of every finished contest that the bot lacks. Every hour the bot
        updates them from Codeforces' problem list itself, and fetches the
        standings of new contests that the list leaves incomplete.

        Examples:
            ;cache problemsets 1950
            ;cache problemsets all
        """
        if contest_id == 'all':
            await ctx.send('This will take a while')
            update = await self.bot.cf_cache.problemset_cache.update_for_all()
            await ctx.send(
                PROBLEMSETS_SAVED_ONE_TEXT
                if update.problems == 1
                else PROBLEMSETS_SAVED_TEXT.format(count=update.problems)
            )
            if update.failed:
                await ctx.send(problemsets_failed_text(update.failed))
        else:
            contest_id_int = self._contest_id(contest_id, NOT_A_PROBLEMSETS_MODE)
            count = await self.bot.cf_cache.problemset_cache.update_for_contest(
                contest_id_int
            )
            await ctx.send(f'Done, fetched {count} problems')

    @discord_common.send_error_if(CacheError)
    async def cog_command_error(
        self, ctx: commands.Context['TLEBot'], error: commands.CommandError
    ) -> None:
        # Such as the problem list asked for before the contest list: the
        # cache's reason, rather than an error logged as unexpected.
        pass


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(CacheControl(bot))
