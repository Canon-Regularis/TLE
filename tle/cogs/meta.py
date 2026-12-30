import asyncio
import logging
import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from tle.util import discord_common, hybrid, markdown, shutdown
from tle.util.codeforces_common import pretty_time_format
from tle.util.context import GuildContext

if TYPE_CHECKING:
    from tle.__main__ import TLEBot
    from tle.kcpc.core.scheduler import JobStatus
    from tle.util.tasks import TaskStatus

logger = logging.getLogger(__name__)

# The replies of meta git and meta guilds, besides what they show.
GIT_FAILED_TEXT = "Couldn't read the bot's git history."
GUILDS_SENT_TEXT = 'I sent you the list in a direct message.'
NO_DM_TEXT = "I couldn't DM you."
NO_BACKUPS_TEXT = (
    'Backups are not running: the bot started with --nodb, or they failed to '
    'start (see the log).'
)
NO_DATABASE_FILES_TEXT = 'There is no database file to back up.'
NO_JOBS_TEXT = 'No background job has started yet.'
# How long ;meta kill lets the bot close before it ends the process anyway, in
# seconds: longer than the bot's own close steps take at most.
KILL_TIME_LIMIT = 90.0
# How long the reply that a direct message failed stays, in seconds.
NO_DM_DELETE_AFTER = 20.0
# How long each git command may take, in seconds.
GIT_TIMEOUT = 10
# Discord's limit on the length of a message.
MESSAGE_LIMIT = 2000


# Adapted from numpy sources.
# https://github.com/numpy/numpy/blob/master/setup.py#L64-85
def git_history() -> str | None:
    """The git branch and the last five commits of the bot's code, or None if
    git can't tell.

    It waits for git, so the bot calls it in a worker thread.
    """

    def _minimal_ext_cmd(cmd: list[str]) -> bytes:
        # construct minimal environment
        env = {}
        for k in ['SYSTEMROOT', 'PATH']:
            v = os.environ.get(k)
            if v is not None:
                env[k] = v
        # LANGUAGE is used on win32
        env['LANGUAGE'] = 'C'
        env['LANG'] = 'C'
        env['LC_ALL'] = 'C'
        # On a timeout, run() kills git before it raises.
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, env=env, timeout=GIT_TIMEOUT, check=True
        )
        return proc.stdout

    try:
        out = _minimal_ext_cmd(['git', 'rev-parse', '--abbrev-ref', 'HEAD'])
        # Branch names and commit messages can hold any character.
        branch = out.strip().decode('utf-8', errors='replace')
        out = _minimal_ext_cmd(['git', 'log', '--oneline', '-5'])
        history = out.strip().decode('utf-8', errors='replace')
        return (
            'Branch:\n'
            + textwrap.indent(branch, '  ')
            + '\nCommits:\n'
            + textwrap.indent(history, '  ')
        )
    except (OSError, subprocess.SubprocessError):
        # No git or no repository where the bot runs, git failed, or it took
        # too long.
        return None


def _when(moment: datetime | None) -> str:
    return 'never' if moment is None else discord.utils.format_dt(moment, 'R')


def _describe_task(status: 'TaskStatus') -> list[str]:
    """What ;meta tasks says of a task: what it does now, its last run, its
    failures in a row and its last error.
    """
    phase = status.phase.value
    if phase == 'running':
        state = f'Running since {_when(status.running_since)}'
    elif phase == 'waiting' and status.next_run is not None:
        state = f'Next run {_when(status.next_run)}'
    elif phase == 'waiting' and status.waits_for is not None:
        state = f'Runs on the next {markdown.code(status.waits_for)}'
    elif phase == 'waiting':
        state = 'Waiting'
    elif phase == 'retrying':
        state = f'Its wait failed: it waits again {_when(status.next_run)}'
    elif phase == 'stopped':
        state = 'Stopped'
    else:
        state = 'Ended unexpectedly: see the log'
    lines = [
        state,
        f'Last run: {_when(status.last_run)}',
        f'Failures: {status.failures}',
    ]
    if status.last_error is not None:
        error = discord_common.fit(status.last_error, 300)
        lines.append(f'Last error: {markdown.code(error)}')
    return lines


def _describe_job(status: 'JobStatus') -> list[str]:
    """What ;meta tasks says of a scheduler's job, KCPC's or the backups': its
    schedule, what it does now, its last slot, its failures in a row and its
    last error.
    """
    if status.running:
        state = 'Running now'
    elif status.next_run is not None:
        state = f'Next run {_when(status.next_run)}'
    else:
        state = 'Not scheduled'
    lines = [
        status.description,
        state,
        f'Last slot: {_when(status.last_slot)}',
        f'Failures: {status.failures}',
    ]
    if status.last_error is not None:
        error = discord_common.fit(status.last_error, 300)
        lines.append(f'Last error: {markdown.code(error)}')
    return lines


def _code_blocks(lines: Iterable[str]) -> list[str]:
    """``lines`` in code blocks, as few as Discord's limit on a message allows;
    a line too long for a block of its own is cut short.
    """
    room = MESSAGE_LIMIT - len('```\n\n```')
    blocks: list[list[str]] = []
    size = 0
    for line in lines:
        fitted = markdown.code_block_text(line)[:room]
        if blocks and size + 1 + len(fitted) <= room:
            blocks[-1].append(fitted)
            size += 1 + len(fitted)
        else:
            blocks.append([fitted])
            size = len(fitted)
    return ['```\n' + '\n'.join(block) + '\n```' for block in blocks]


class Meta(commands.Cog):
    def __init__(self, bot: 'TLEBot') -> None:
        self.bot = bot
        self.start_time = time.time()

    @hybrid.group(brief='Show the bot status commands', fallback='show')
    async def meta(self, ctx: GuildContext) -> None:
        """Check how the bot is doing, such as whether it is up and how long it
        has been running.
        """
        await ctx.send_help(ctx.command)

    @meta.command(brief='Shut the bot down')
    async def kill(self, ctx: GuildContext) -> None:
        """Shut the bot down, in every server. Under Docker Compose it then
        starts again, so this restarts it. To stop it for good, use
        `docker compose stop`. If part of the bot fails to close, it is
        logged and the bot still stops.
        """
        # Within a time limit too: Discord may be what fails.
        await shutdown.run_steps(
            [
                shutdown.Step(
                    'say that the bot shuts down',
                    lambda: ctx.send('Shutting down...'),
                )
            ],
            logger=logger,
            what=';meta kill',
        )
        closed = await shutdown.run_steps(
            [shutdown.Step('close the bot', self.bot.close, KILL_TIME_LIMIT)],
            logger=logger,
            what=';meta kill',
        )
        if not closed or getattr(self.bot, 'closed_cleanly', True) is False:
            # What is still open, such as a database's thread, would keep the
            # process running.
            shutdown.hard_exit(1)
        sys.exit(0)

    @meta.command(brief='Check that the bot is up, and how fast it answers')
    async def ping(self, ctx: GuildContext) -> None:
        """Check that the bot is up. Its answer shows two delays in
        milliseconds: how long sending a message took, and the delay of the
        bot's live connection to Discord.
        """
        start = time.perf_counter()
        message = await ctx.send(':ping_pong: Pong!')
        end = time.perf_counter()
        duration = (end - start) * 1000
        await message.edit(
            content=(
                f'REST API latency: {int(duration)}ms\n'
                f'Gateway API latency: {int(self.bot.latency * 1000)}ms'
            )
        )

    @meta.command(brief="Show the bot's git branch and latest commits")
    async def git(self, ctx: GuildContext) -> None:
        """Show which version of the bot's code is running: its git branch and
        its last five commits. It needs git and the bot's repository where the
        bot runs.
        """
        # git can take seconds, which on the event loop would hold up every
        # other command.
        history = await asyncio.to_thread(git_history)
        if history is None:
            await ctx.send(GIT_FAILED_TEXT)
            return
        await ctx.send(f'```yaml\n{markdown.code_block_text(history)}```')

    @meta.command(brief='Show how long the bot has been running')
    async def uptime(self, ctx: GuildContext) -> None:
        """Show how long the bot has been running since it last started."""
        running = pretty_time_format(time.time() - self.start_time)
        await ctx.send(f'The bot has been running for {running}.')

    @meta.command(brief='Back up the databases now')
    async def backup(self, ctx: GuildContext) -> None:
        """Copy user.db and kcpc.db now, and check each copy. The answer names
        each copy and its size, or says why it failed. The bot also copies them
        every day, into a `backups` folder next to each (`data/db/backups` by
        default). It keeps the 7 newest copies of each, and the last copy of
        each of the 7 latest days, so copies made now never push out a week of
        daily ones.
        """
        # Here, not at the top: TLE's cogs import KCPC only inside functions.
        from tle.kcpc.core.backups import describe_size

        backups = getattr(self.bot, 'backups', None)
        if backups is None:
            await ctx.send(NO_BACKUPS_TEXT)
            return
        results = await backups.back_up_now()
        lines = []
        for result in results:
            if result.copy is not None:
                lines.append(
                    f'{markdown.code(result.name)}: copied to '
                    f'{markdown.code(result.copy.path.name)} '
                    f'({describe_size(result.copy.size)})'
                )
            else:
                lines.append(
                    f'{markdown.code(result.name)}: not copied: '
                    f'{markdown.code(str(result.error))}'
                )
        await ctx.send('\n'.join(lines) or NO_DATABASE_FILES_TEXT)

    @meta.command(
        name='tasks', brief="Show the bot's background jobs and how they are doing"
    )
    async def tasks_(self, ctx: GuildContext) -> None:
        """Show every background job: TLE's tasks, such as the updates of the
        Codeforces caches, then the backups' jobs, then KCPC's jobs while KCPC
        runs. Each says whether it runs or waits, when it next runs, when a
        task last ran or a job's last slot was done (a failed run leaves the
        slot as it was), how many times in a row it has failed, and its last
        error.
        """
        # Here, not at the top: tasks can't be imported before
        # codeforces_common, which brings the caches in.
        from tle.util import tasks

        fields = [
            (f'Task {markdown.code(status.name)}', _describe_task(status))
            for status in tasks.statuses()
        ]
        backups = getattr(self.bot, 'backups', None)
        kcpc = getattr(self.bot, 'kcpc', None)
        jobs = [
            *(backups.jobs() if backups is not None else ()),
            *(kcpc.scheduler.status() if kcpc is not None else ()),
        ]
        fields += [
            (f'Job {markdown.code(status.name)}', _describe_job(status))
            for status in jobs
        ]
        if not fields:
            await ctx.send(NO_JOBS_TEXT)
            return
        pages = discord_common.embed_pages(
            discord.Embed(title='Background jobs'), fields, discord.Embed
        )
        for batch in discord_common.embed_batches(pages):
            await ctx.send(embeds=batch)

    @meta.command(brief="Send you a direct message listing the bot's servers")
    async def guilds(self, ctx: GuildContext) -> None:
        """Send you a direct message listing every server the bot is in. The
        list never goes to a channel: if the bot can't message you, you get
        only a short note, deleted after 20 seconds.
        """
        lines = [
            ' | '.join(
                [
                    f'Guild ID: {guild.id}',
                    f'Name: {guild.name}',
                    # The owner's id, as the owner may not be cached.
                    f'Owner: {guild.owner_id}',
                    f'Icon: {guild.icon.url if guild.icon else None}',
                ]
            )
            for guild in self.bot.guilds
        ]
        try:
            for block in _code_blocks(lines):
                await ctx.author.send(block)
        except discord.Forbidden:
            # Never the list itself: it is for the bot owner alone.
            await ctx.send(NO_DM_TEXT, ephemeral=True, delete_after=NO_DM_DELETE_AFTER)
            return
        if ctx.interaction is not None:
            # A slash command must be answered.
            await ctx.send(GUILDS_SENT_TEXT, ephemeral=True)


async def setup(bot: 'TLEBot') -> None:
    await bot.add_cog(Meta(bot))
