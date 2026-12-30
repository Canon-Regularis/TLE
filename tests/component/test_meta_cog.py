"""Tests for the Meta cog (tle.cogs.meta): how the bot is doing, and the bot
owner's commands that concern every server.

The tests call each command's callback, as discord.py does once the access
check has let the command run, with a real context of a prefix or a slash
command whose replies are recorded. git and Discord are mocked.
"""

import asyncio
import logging
import subprocess
import threading
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord.ext import commands
from discord.ext.commands.view import StringView

from tle.cogs import meta
from tle.cogs.meta import (
    GIT_FAILED_TEXT,
    GIT_TIMEOUT,
    GUILDS_SENT_TEXT,
    MESSAGE_LIMIT,
    NO_BACKUPS_TEXT,
    NO_DATABASE_FILES_TEXT,
    NO_DM_DELETE_AFTER,
    NO_DM_TEXT,
    NO_JOBS_TEXT,
    Meta,
    git_history,
)
from tle.kcpc.core.backups import Copy, CopyResult
from tle.kcpc.core.clock import FakeClock
from tle.kcpc.core.schedule import Every
from tle.kcpc.core.scheduler import JobStatus, ScheduledJob, Scheduler
from tle.util import discord_common, shutdown, tasks as tle_tasks
from tle.util.tasks import TaskPhase, TaskStatus

# Real snowflakes are 64-bit, so use big ones.
OWNER_ID = 1_400_000_000_000_000_009
COMMANDS = (
    'meta',
    'meta kill',
    'meta ping',
    'meta git',
    'meta uptime',
    'meta guilds',
    'meta backup',
    'meta tasks',
)
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
# What git answers to meta git's two commands.
HISTORY = {
    'rev-parse': b'main\n',
    'log': b'abc1234 Add /help\ndef5678 Fix the ping\n',
}

both_paths = pytest.mark.parametrize('slash', [False, True], ids=['prefix', 'slash'])


@pytest.fixture
def bot() -> MagicMock:
    return MagicMock(spec=commands.Bot)


@pytest.fixture
def cog(bot: MagicMock) -> Meta:
    return Meta(bot)


def make_context(bot: MagicMock, *, slash: bool) -> commands.Context[Any]:
    """A real context of a command used by the bot owner, prefix or slash.

    Replies are recorded by an ``AsyncMock`` in place of ``send``; posts in
    the channel by the channel's ``send``, and direct messages by the
    author's.
    """
    author = MagicMock(spec=discord.Member, id=OWNER_ID)
    channel = MagicMock(spec=discord.TextChannel)
    message = MagicMock(spec=discord.Message, author=author, channel=channel)
    interaction = MagicMock(spec=discord.Interaction, client=bot) if slash else None
    context: commands.Context[Any] = commands.Context(
        message=message,
        bot=bot,
        view=StringView(''),
        prefix='/' if slash else ';',
        interaction=interaction,
    )
    if interaction is not None:
        interaction._baton = context  # where discord.py keeps a slash command's context
    context.send = AsyncMock()  # type: ignore[method-assign]
    return context


def fake_git(
    outputs: dict[str, bytes], threads: list[int]
) -> Callable[..., subprocess.CompletedProcess[bytes]]:
    """Stands in for ``subprocess.run``: answers each git command with its
    output in ``outputs``, by its first argument, and records the thread
    that ran it in ``threads``.
    """

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        threads.append(threading.get_ident())
        assert cmd[0] == 'git'
        # git is stopped if it hangs, and an exit status other than 0 counts
        # as a failure.
        assert kwargs['timeout'] == GIT_TIMEOUT
        assert kwargs['check'] is True
        return subprocess.CompletedProcess(cmd, 0, stdout=outputs[cmd[1]])

    return run


def make_guild(guild_id: int, name: str, owner_id: int) -> MagicMock:
    """A server whose owner isn't cached, as can happen."""
    guild = MagicMock(spec=discord.Guild, id=guild_id, owner_id=owner_id, icon=None)
    guild.name = name  # not MagicMock(name=...), which names the mock itself
    guild.owner = None
    return guild


def dm_refused() -> discord.Forbidden:
    """What Discord answers when a member doesn't take direct messages."""
    response = MagicMock(status=403, reason='Forbidden')
    return discord.Forbidden(response, 'Cannot send messages to this user')


def test_only_the_access_rules_decide_who_uses_the_commands(cog: Meta) -> None:
    # No role check of their own: meta kill and meta guilds are for the bot
    # owner, whatever their roles, and TLE's admins no longer pass.
    checks = {command.qualified_name: command.checks for command in cog.walk_commands()}
    assert checks == {name: [] for name in COMMANDS}


# meta git


async def test_git_reads_the_history_off_the_event_loop(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []
    monkeypatch.setattr(subprocess, 'run', fake_git(HISTORY, threads))
    ctx = make_context(bot, slash=False)

    await Meta.git.callback(cog, ctx)

    # In a worker thread: this test runs on the event loop's.
    assert len(threads) == 2
    assert threading.get_ident() not in threads
    ctx.send.assert_awaited_once_with(
        '```yaml\n'
        'Branch:\n'
        '  main\n'
        'Commits:\n'
        '  abc1234 Add /help\n'
        '  def5678 Fix the ping```'
    )


@pytest.mark.parametrize(
    'error',
    [
        FileNotFoundError(2, 'No such file or directory', 'git'),
        subprocess.CalledProcessError(128, ['git', 'rev-parse']),
        subprocess.TimeoutExpired(['git', 'log'], GIT_TIMEOUT),
    ],
    ids=['no git', 'no repository', 'too slow'],
)
async def test_git_says_so_when_git_cannot_tell(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(subprocess, 'run', MagicMock(side_effect=error))
    ctx = make_context(bot, slash=False)

    await Meta.git.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(GIT_FAILED_TEXT)
    assert GIT_FAILED_TEXT == "Couldn't read the bot's git history."


@pytest.mark.parametrize(
    ('log', 'shown'),
    [
        ('abc1234 Corrige la clé ✓\n'.encode(), 'abc1234 Corrige la clé ✓'),
        (b'abc1234 Not UTF-8: \xff\n', 'abc1234 Not UTF-8: \ufffd'),
    ],
    ids=['any language', 'not utf-8'],
)
def test_git_history_reads_commit_messages_in_any_characters(
    monkeypatch: pytest.MonkeyPatch, log: bytes, shown: str
) -> None:
    monkeypatch.setattr(subprocess, 'run', fake_git({**HISTORY, 'log': log}, []))

    assert git_history() == f'Branch:\n  main\nCommits:\n  {shown}'


# meta guilds


@both_paths
async def test_guilds_sends_the_list_by_direct_message(
    cog: Meta, bot: MagicMock, slash: bool
) -> None:
    bot.guilds = [make_guild(11, 'KCPC', 101), make_guild(12, 'Other', 102)]
    bot.guilds[0].icon = MagicMock(url='https://cdn.discordapp.com/icons/11/a.png')
    ctx = make_context(bot, slash=slash)

    await Meta.guilds.callback(cog, ctx)

    ctx.author.send.assert_awaited_once_with(
        '```\n'
        'Guild ID: 11 | Name: KCPC | Owner: 101 | '
        'Icon: https://cdn.discordapp.com/icons/11/a.png\n'
        'Guild ID: 12 | Name: Other | Owner: 102 | Icon: None\n'
        '```'
    )
    ctx.channel.send.assert_not_awaited()
    if slash:
        # A slash command must be answered, and only its user sees this.
        ctx.send.assert_awaited_once_with(GUILDS_SENT_TEXT, ephemeral=True)
    else:
        ctx.send.assert_not_awaited()


async def test_a_long_list_of_servers_takes_several_messages(
    cog: Meta, bot: MagicMock
) -> None:
    bot.guilds = [make_guild(n, f'Server {n} ' + 'x' * 80, 1000 + n) for n in range(40)]
    # Longer than a message can be, and cut short.
    bot.guilds.append(make_guild(99, 'y' * 2500, 1099))
    ctx = make_context(bot, slash=False)

    await Meta.guilds.callback(cog, ctx)

    sent = [call.args[0] for call in ctx.author.send.await_args_list]
    assert len(sent) > 2
    for text in sent:
        assert len(text) <= MESSAGE_LIMIT
        assert text.startswith('```\n') and text.endswith('\n```')
    lines = [line for text in sent for line in text[4:-4].split('\n')]
    assert [line.split(' | ')[0] for line in lines] == [
        f'Guild ID: {n}' for n in [*range(40), 99]
    ]
    assert lines[-1].startswith('Guild ID: 99 | Name: yyy')


@both_paths
async def test_guilds_never_shows_the_list_when_the_dm_is_refused(
    cog: Meta, bot: MagicMock, slash: bool
) -> None:
    bot.guilds = [make_guild(11, 'KCPC', 101)]
    ctx = make_context(bot, slash=slash)
    ctx.author.send.side_effect = dm_refused()

    await Meta.guilds.callback(cog, ctx)

    # Only a note, private on slash, and gone after 20 seconds.
    ctx.send.assert_awaited_once_with(
        NO_DM_TEXT, ephemeral=True, delete_after=NO_DM_DELETE_AFTER
    )
    assert (NO_DM_TEXT, NO_DM_DELETE_AFTER) == ("I couldn't DM you.", 20)
    ctx.channel.send.assert_not_awaited()


# meta uptime


async def test_uptime_says_how_long_the_bot_has_been_running(
    cog: Meta, bot: MagicMock
) -> None:
    cog.start_time -= 2 * 24 * 3600 + 3 * 3600 + 4 * 60 + 5
    ctx = make_context(bot, slash=True)

    await Meta.uptime.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(
        'The bot has been running for 2 days 3 hours 4 minutes.'
    )


# meta backup


class FakeBackups:
    """Backups whose copies went as ``results`` say."""

    def __init__(self, results: list[CopyResult]) -> None:
        self.results = results

    async def back_up_now(self) -> list[CopyResult]:
        return self.results


async def test_backup_names_each_copy_and_why_one_failed(
    cog: Meta, bot: MagicMock
) -> None:
    copy = Path('data/db/backups/user.db.20261001T120000Z.bak')
    bot.backups = FakeBackups(
        [
            CopyResult('user.db', Copy('user.db', copy, NOW, 1_234_567), None),
            CopyResult('kcpc.db', None, 'OSError: [Errno 28] No space left'),
        ]
    )
    ctx = make_context(bot, slash=False)

    await Meta.backup.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(
        '`user.db`: copied to `user.db.20261001T120000Z.bak` (1.2 MB)\n'
        '`kcpc.db`: not copied: `OSError: [Errno 28] No space left`'
    )


async def test_backup_says_when_the_backups_are_not_running(
    cog: Meta, bot: MagicMock
) -> None:
    ctx = make_context(bot, slash=False)

    await Meta.backup.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(NO_BACKUPS_TEXT)


async def test_backup_says_when_there_is_no_database_file(
    cog: Meta, bot: MagicMock
) -> None:
    bot.backups = FakeBackups([])  # TLE's user database in memory, say
    ctx = make_context(bot, slash=False)

    await Meta.backup.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(NO_DATABASE_FILES_TEXT)


# meta kill


async def test_kill_says_so_and_stops_the_bot(cog: Meta, bot: MagicMock) -> None:
    ctx = make_context(bot, slash=False)

    with pytest.raises(SystemExit) as stopped:
        await Meta.kill.callback(cog, ctx)

    assert stopped.value.code == 0
    ctx.send.assert_awaited_once_with('Shutting down...')
    bot.close.assert_awaited_once_with()


@pytest.fixture
def hard_exits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The codes the process would end with at once; each ends the test's
    command as SystemExit would.
    """
    exits: list[int] = []

    def hard_exit(code: int) -> None:
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(shutdown, 'hard_exit', hard_exit)
    return exits


async def test_kill_ends_the_process_when_the_close_fails(
    cog: Meta, bot: MagicMock, hard_exits: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    # Once, the error went to the command's error handler, and the bot stayed
    # up, part of it closed.
    bot.close.side_effect = RuntimeError('database is locked')

    with pytest.raises(SystemExit) as stopped:
        await Meta.kill.callback(cog, make_context(bot, slash=False))

    assert (stopped.value.code, hard_exits) == (1, [1])
    [record] = [r for r in caplog.records if r.name == 'tle.cogs.meta']
    assert (record.levelno, record.getMessage()) == (
        logging.ERROR,
        ';meta kill: could not close the bot',
    )
    assert record.exc_info is not None


async def test_kill_ends_the_process_when_the_close_hangs(
    cog: Meta,
    bot: MagicMock,
    hard_exits: list[int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(meta, 'KILL_TIME_LIMIT', 0.05)

    async def hang() -> None:
        await asyncio.Event().wait()

    bot.close.side_effect = hang

    # In the test's own task: SystemExit from another would end the event loop.
    with pytest.raises(SystemExit):
        await Meta.kill.callback(cog, make_context(bot, slash=False))

    assert hard_exits == [1]
    assert ';meta kill: could not close the bot within 0.05 seconds' in caplog.text


async def test_kill_ends_the_process_when_part_of_the_bot_did_not_close(
    cog: Meta, bot: MagicMock, hard_exits: list[int]
) -> None:
    # The bot logged which step failed; a database left open would keep the
    # process running.
    bot.closed_cleanly = False

    with pytest.raises(SystemExit):
        await Meta.kill.callback(cog, make_context(bot, slash=False))

    assert hard_exits == [1]
    bot.close.assert_awaited_once_with()


async def hang_forever(*args: object, **kwargs: object) -> None:
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    'failure',
    [
        discord.HTTPException(MagicMock(status=500, reason='Server Error'), 'boom'),
        # Discord out of reach: not an HTTPException.
        OSError('Cannot connect to host discord.com'),
        hang_forever,
    ],
    ids=['refused', 'unreachable', 'stalled'],
)
async def test_kill_still_stops_the_bot_when_it_cannot_say_so(
    cog: Meta,
    bot: MagicMock,
    hard_exits: list[int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: object,
) -> None:
    monkeypatch.setattr(shutdown, 'STEP_TIME_LIMIT', 0.05)
    ctx = make_context(bot, slash=False)
    ctx.send.side_effect = failure  # type: ignore[attr-defined]

    with pytest.raises(SystemExit) as stopped:
        await Meta.kill.callback(cog, ctx)

    assert (stopped.value.code, hard_exits) == (0, [])
    bot.close.assert_awaited_once_with()
    assert ';meta kill: could not say that the bot shuts down' in caplog.text


# meta tasks


def task_status(name: str, phase: TaskPhase, **fields: Any) -> TaskStatus:
    values: dict[str, Any] = {
        'next_run': None,
        'waits_for': None,
        'running_since': None,
        'last_run': None,
        'failures': 0,
        'last_error': None,
    }
    values.update(fields)
    return TaskStatus(name=name, phase=phase, **values)


def relative(moment: datetime) -> str:
    return f'<t:{int(moment.timestamp())}:R>'


@pytest.mark.parametrize(
    ('status', 'state'),
    [
        (
            task_status('A', TaskPhase.RUNNING, running_since=NOW),
            f'Running since {relative(NOW)}',
        ),
        (
            task_status('A', TaskPhase.WAITING, next_run=NOW),
            f'Next run {relative(NOW)}',
        ),
        (
            task_status('A', TaskPhase.WAITING, waits_for='ContestListRefresh'),
            'Runs on the next `ContestListRefresh`',
        ),
        (task_status('A', TaskPhase.WAITING), 'Waiting'),
        (
            task_status('A', TaskPhase.RETRYING, next_run=NOW),
            f'Its wait failed: it waits again {relative(NOW)}',
        ),
        (task_status('A', TaskPhase.STOPPED), 'Stopped'),
        (task_status('A', TaskPhase.ENDED), 'Ended unexpectedly: see the log'),
    ],
    ids=['running', 'timed', 'event', 'waiting', 'retrying', 'stopped', 'ended'],
)
def test_each_task_says_what_it_does_now(status: TaskStatus, state: str) -> None:
    assert meta._describe_task(status) == [state, 'Last run: never', 'Failures: 0']


def test_a_task_that_failed_says_when_it_last_ran_and_why() -> None:
    status = task_status(
        'A',
        TaskPhase.WAITING,
        next_run=NOW,
        last_run=NOW,
        failures=3,
        last_error='OSError: ' + 'x' * 400,
    )

    lines = meta._describe_task(status)

    assert lines[1:3] == [f'Last run: {relative(NOW)}', 'Failures: 3']
    # Cut to 300 characters, in code.
    assert lines[3].startswith('Last error: `OSError: xxx')
    assert len(lines[3]) < len('Last error: ') + 310


async def test_tasks_shows_each_task_s_status(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses = [
        task_status('ContestCacheUpdate', TaskPhase.WAITING, next_run=NOW),
        task_status(
            'RanklistCacheUpdate',
            TaskPhase.WAITING,
            waits_for='ContestListRefresh',
            last_run=NOW,
            failures=1,
            last_error='OSError: down',
        ),
    ]
    monkeypatch.setattr(tle_tasks, 'statuses', lambda: statuses)
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    [embed] = ctx.send.await_args.kwargs['embeds']  # type: ignore[attr-defined]
    assert embed.title == 'Background jobs'
    assert [(field.name, field.value) for field in embed.fields] == [
        (
            'Task `ContestCacheUpdate`',
            f'Next run {relative(NOW)}\nLast run: never\nFailures: 0',
        ),
        (
            'Task `RanklistCacheUpdate`',
            'Runs on the next `ContestListRefresh`\n'
            f'Last run: {relative(NOW)}\nFailures: 1\nLast error: `OSError: down`',
        ),
    ]


async def test_tasks_says_when_none_has_started(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tle_tasks, 'statuses', lambda: [])
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    ctx.send.assert_awaited_once_with(NO_JOBS_TEXT)  # type: ignore[attr-defined]


def job_status(name: str, **changes: Any) -> JobStatus:
    values: dict[str, Any] = {
        'name': name,
        'description': 'every 5 minutes',
        'persistent': False,
        'running': False,
        'next_run': None,
        'last_slot': None,
        'failures': 0,
        'last_error': None,
    }
    return JobStatus(**(values | changes))


@pytest.mark.parametrize(
    ('status', 'state'),
    [
        (job_status('a', running=True, next_run=NOW), 'Running now'),
        (job_status('a', next_run=NOW), f'Next run {relative(NOW)}'),
        (job_status('a'), 'Not scheduled'),
    ],
    ids=['running', 'timed', 'unscheduled'],
)
def test_each_job_says_its_schedule_and_what_it_does_now(
    status: JobStatus, state: str
) -> None:
    assert meta._describe_job(status) == [
        'every 5 minutes',
        state,
        'Last slot: never',
        'Failures: 0',
    ]


def test_a_job_that_failed_says_its_last_slot_and_why() -> None:
    status = job_status(
        'a', last_slot=NOW, failures=2, last_error='OSError: ' + 'x' * 400
    )

    lines = meta._describe_job(status)

    assert lines[2:4] == [f'Last slot: {relative(NOW)}', 'Failures: 2']
    # Cut to 300 characters, in code, as a task's is.
    assert lines[4] == (
        f'Last error: `{discord_common.fit("OSError: " + "x" * 400, 300)}`'
    )
    assert len(lines[4]) < len('Last error: ') + 310


class FakeBackupJobs:
    """Backups whose own jobs are as ``statuses`` say."""

    def __init__(self, statuses: list[JobStatus]) -> None:
        self.statuses = statuses

    def jobs(self) -> list[JobStatus]:
        return self.statuses


async def failing_scheduler() -> Scheduler:
    """KCPC's scheduler, not started, with a job that has failed once and
    another that hasn't run.
    """

    async def fail(slot: datetime) -> None:
        raise OSError('codeforces.com is down')

    scheduler = Scheduler(None, FakeClock(NOW))
    scheduler.add(
        ScheduledJob(
            'contests.sync.codeforces',
            Every(timedelta(minutes=5)),
            fail,
            persistent=False,
        )
    )
    scheduler.add(
        ScheduledJob(
            'accounts.refresh',
            Every(timedelta(hours=6)),
            noop_handler,
            persistent=False,
        )
    )
    with pytest.raises(OSError):
        await scheduler.run_slot('contests.sync.codeforces')
    return scheduler


async def noop_handler(slot: datetime) -> None:
    pass


async def test_tasks_shows_tle_s_tasks_then_the_backups_then_kcpc_s_jobs(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        tle_tasks,
        'statuses',
        lambda: [task_status('ContestCacheUpdate', TaskPhase.WAITING, next_run=NOW)],
    )
    bot.backups = FakeBackupJobs([job_status('backups.copy', next_run=NOW)])
    bot.kcpc = MagicMock(scheduler=await failing_scheduler())
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    [embed] = ctx.send.await_args.kwargs['embeds']  # type: ignore[attr-defined]
    assert embed.title == 'Background jobs'
    assert [(field.name, field.value) for field in embed.fields] == [
        (
            'Task `ContestCacheUpdate`',
            f'Next run {relative(NOW)}\nLast run: never\nFailures: 0',
        ),
        (
            'Job `backups.copy`',
            f'every 5 minutes\nNext run {relative(NOW)}\nLast slot: never\nFailures: 0',
        ),
        (
            'Job `accounts.refresh`',
            'every 6h\nNot scheduled\nLast slot: never\nFailures: 0',
        ),
        (
            'Job `contests.sync.codeforces`',
            'every 5m\nNot scheduled\nLast slot: never\nFailures: 1\n'
            'Last error: `OSError: codeforces.com is down`',
        ),
    ]


async def test_tasks_with_kcpc_off_shows_tle_s_tasks_and_the_backups(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        tle_tasks, 'statuses', lambda: [task_status('OrzUpdate', TaskPhase.STOPPED)]
    )
    bot.backups = FakeBackupJobs([job_status('backups.watch')])
    bot.kcpc = None
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    [embed] = ctx.send.await_args.kwargs['embeds']  # type: ignore[attr-defined]
    assert [field.name for field in embed.fields] == [
        'Task `OrzUpdate`',
        'Job `backups.watch`',
    ]


async def test_tasks_with_only_kcpc_s_jobs_shows_them(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # TLE's tasks not started yet, and no backups: they failed to start,
    # which leaves KCPC running.
    monkeypatch.setattr(tle_tasks, 'statuses', lambda: [])
    bot.kcpc = MagicMock(scheduler=await failing_scheduler())
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    [embed] = ctx.send.await_args.kwargs['embeds']  # type: ignore[attr-defined]
    assert [field.name for field in embed.fields] == [
        'Job `accounts.refresh`',
        'Job `contests.sync.codeforces`',
    ]


async def test_many_tasks_fit_discord_s_limits(
    cog: Meta, bot: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses = [
        task_status(
            f'Task{number:02}',
            TaskPhase.STOPPED,
            failures=number,
            last_error='ValueError: ' + 'y' * 500,
        )
        for number in range(40)
    ]
    monkeypatch.setattr(tle_tasks, 'statuses', lambda: statuses)
    ctx = make_context(bot, slash=False)

    await Meta.tasks_.callback(cog, ctx)

    messages = [call.kwargs['embeds'] for call in ctx.send.await_args_list]  # type: ignore[attr-defined]
    embeds = [embed for message in messages for embed in message]
    assert len(messages) > 1
    assert all(sum(len(embed) for embed in message) <= 6000 for message in messages)
    assert all(len(embed.fields) <= 25 for embed in embeds)
    shown = [field.name for embed in embeds for field in embed.fields]
    assert shown == [f'Task `Task{number:02}`' for number in range(40)]
