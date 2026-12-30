"""Tests for TLEBot.close: the real bot, booted, closes in steps that don't
depend on each other, each within a time limit.

A step that fails or hangs is logged, and every other step still runs: once,
the first failure skipped the rest, and the bot stayed connected with part of
it closed. Each step is recorded here; one made to fail or hang does its real
work first, so that nothing stays open after the test.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from discord.ext import commands

from tests.kcpc.component.booting import booted
from tle import __main__ as tle_main
from tle.__main__ import TLEBot
from tle.cogs import meta
from tle.kcpc.core.backups import Backups
from tle.kcpc.services import KcpcServices
from tle.util import codeforces_api as cf, shutdown, tasks
from tle.util.tasks import TaskPhase

# The steps, in the order they run.
STEPS = (
    "stop TLE's tasks",
    'stop the backups',
    'shut KCPC down',
    'stop the OAuth server',
    'close the Discord connection',
    'close the Codeforces connection',
    'close user.db',
    'close cache.db',
)
# Each step's time limit here, in seconds: room for real work on a busy
# runner, where closing a database can take a good part of a second.
LIMIT = 2.0


class Steps:
    """Records each step as it runs, and makes those named in ``trouble`` fail
    or hang, after their real work.
    """

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.trouble: dict[str, str] = {}

    def wrap(
        self, name: str, real: Callable[[], Awaitable[object]] | None = None
    ) -> Callable[[], Awaitable[object]]:
        async def step() -> object:
            self.ran.append(name)
            result = None if real is None else await real()
            what = self.trouble.get(name)
            if what == 'fails':
                raise RuntimeError(f'{name} failed')
            if what == 'hangs':
                await asyncio.Event().wait()
            return result

        return step


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / 'db' / 'kcpc.db'


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> Steps:
    """Each step of the close recorded, and every time limit LIMIT."""
    made = Steps()
    monkeypatch.setattr(shutdown, 'STEP_TIME_LIMIT', LIMIT)
    monkeypatch.setattr(tle_main, 'BACKUPS_STOP_TIME_LIMIT', LIMIT)
    monkeypatch.setattr(tle_main, 'KCPC_SHUTDOWN_TIME_LIMIT', LIMIT)

    def method(cls: type, attribute: str, name: str) -> None:
        real = getattr(cls, attribute)

        async def wrapped(self: Any) -> object:
            return await made.wrap(name, lambda: real(self))()

        monkeypatch.setattr(cls, attribute, wrapped)

    monkeypatch.setattr(tasks, 'stop_all', made.wrap(STEPS[0], tasks.stop_all))
    method(Backups, 'stop', STEPS[1])
    method(KcpcServices, 'shutdown', STEPS[2])
    method(commands.Bot, 'close', STEPS[4])
    monkeypatch.setattr(cf, 'close', made.wrap(STEPS[5], cf.close))
    return made


async def idle(arg: object) -> None:
    pass


def attach_the_rest(bot: TLEBot, steps: Steps) -> None:
    """What the booted bot lacks: an OAuth server and TLE's cache. Its user
    database's close is recorded too.
    """
    bot.oauth_server = SimpleNamespace(stop=steps.wrap(STEPS[3]))
    bot.cf_cache = SimpleNamespace(conn=SimpleNamespace(close=steps.wrap(STEPS[7])))
    bot.user_db.close = steps.wrap(STEPS[6], bot.user_db.close)


def shutdown_errors(caplog: pytest.LogCaptureFixture) -> list[tuple[str, bool]]:
    return [
        (record.getMessage(), record.exc_info is not None)
        for record in caplog.records
        if record.name == 'tle.__main__' and record.levelno >= logging.ERROR
    ]


async def test_the_bot_closes_in_order(
    db_path: Path, steps: Steps, caplog: pytest.LogCaptureFixture
) -> None:
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)
        backups, kcpc = bot.backups, bot.kcpc
        assert backups is not None and kcpc is not None
        # The booted bot is never ready, so none of its own tasks starts: start
        # one, as the caches do.
        task = tasks.Task('CloseTest', idle, tasks.Waiter.fixed_delay(3600))
        task.start()
        assert backups._scheduler.running and kcpc.scheduler.running

        await bot.close()

        assert steps.ran == list(STEPS)
        assert bot.closed_cleanly is True
        assert bot.extensions == {}
        # Every background job ;meta tasks lists is stopped (#103): TLE's
        # tasks, the backups' jobs and KCPC's.
        assert [(s.name, s.phase) for s in tasks.statuses()] == [
            ('CloseTest', TaskPhase.STOPPED)
        ]
        assert not backups._scheduler.running
        assert not kcpc.scheduler.running
    assert shutdown_errors(caplog) == []


@pytest.mark.parametrize('trouble', ['fails', 'hangs'])
@pytest.mark.parametrize('step', STEPS)
async def test_a_step_that_fails_or_hangs_is_logged_and_the_rest_still_run(
    db_path: Path,
    steps: Steps,
    caplog: pytest.LogCaptureFixture,
    step: str,
    trouble: str,
) -> None:
    steps.trouble[step] = trouble
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)

        await asyncio.wait_for(bot.close(), 10)

        assert steps.ran == list(STEPS)
        assert bot.closed_cleanly is False
        # The test's own clean-up stops the backups and KCPC again.
        steps.trouble.clear()
    if trouble == 'fails':
        expected = (f'Shutdown: could not {step}', True)
    else:
        expected = (f'Shutdown: could not {step} within {LIMIT:g} seconds', False)
    assert shutdown_errors(caplog) == [expected]


async def test_two_closes_at_once_close_the_bot_once(
    db_path: Path, steps: Steps
) -> None:
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)

        await asyncio.gather(bot.close(), bot.close())
        await bot.__aexit__(None, None, None)

        assert steps.ran == list(STEPS)


async def test_leaving_the_bot_waits_for_a_close_begun_elsewhere(
    db_path: Path, steps: Steps, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As ;meta kill begins the close in its command's task: discord.py's own
    # exit waited only for its part, and the event loop ended the rest.
    monkeypatch.setattr(shutdown, 'STEP_TIME_LIMIT', 10)
    reached = asyncio.Event()
    release = asyncio.Event()
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)

        async def last_step() -> None:
            steps.ran.append(STEPS[7])
            reached.set()
            await release.wait()

        bot.cf_cache.conn.close = last_step
        closing = asyncio.create_task(bot.close())
        # Past discord.py's part of the close, which its own exit waits for.
        await asyncio.wait_for(reached.wait(), 5)
        leaving = asyncio.create_task(bot.__aexit__(None, None, None))
        await asyncio.sleep(0.05)

        assert not leaving.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(closing, leaving), 5)
        assert bot.closed_cleanly is True


@pytest.mark.parametrize('clean', [True, False], ids=['clean', 'failed'])
async def test_a_bot_asked_to_ends_the_process_if_its_close_failed(
    db_path: Path, steps: Steps, monkeypatch: pytest.MonkeyPatch, clean: bool
) -> None:
    # As tle.__main__.main asks: a database left open keeps its thread, and
    # the process, running.
    exits: list[int] = []
    monkeypatch.setattr(shutdown, 'hard_exit', exits.append)
    if not clean:
        steps.trouble['close the Codeforces connection'] = 'fails'
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)
        bot._exit_on_failed_close = True

        await bot.close()
        steps.trouble.clear()

    assert exits == ([] if clean else [1])


@pytest.mark.parametrize('step', ['stop the backups', 'shut KCPC down'])
async def test_the_backups_and_kcpc_have_longer_than_the_other_steps(
    db_path: Path, steps: Steps, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    # A copy in progress gets time to end (it is never cancelled), and KCPC's
    # own steps together need more than one step's limit.
    monkeypatch.setattr(tle_main, 'BACKUPS_STOP_TIME_LIMIT', 5.0)
    monkeypatch.setattr(tle_main, 'KCPC_SHUTDOWN_TIME_LIMIT', 5.0)
    slow = Backups if step == 'stop the backups' else KcpcServices
    attribute = 'stop' if slow is Backups else 'shutdown'
    recorded = getattr(slow, attribute)

    async def slowly(self: Any) -> object:
        await asyncio.sleep(2 * LIMIT)  # longer than the other steps have
        return await recorded(self)

    monkeypatch.setattr(slow, attribute, slowly)
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)

        await bot.close()

        assert bot.closed_cleanly is True


def test_meta_kill_waits_longer_than_the_bot_takes_to_close() -> None:
    # Else ;meta kill would end the process while the close still runs.
    longest = (
        6 * shutdown.STEP_TIME_LIMIT
        + tle_main.BACKUPS_STOP_TIME_LIMIT
        + tle_main.KCPC_SHUTDOWN_TIME_LIMIT
    )

    assert meta.KILL_TIME_LIMIT > longest
    # And Docker's grace period lets every step run out of time, with room
    # to exit.
    assert longest + 10 <= 70


def test_kcpc_steps_fit_in_the_time_the_bot_gives_kcpc() -> None:
    # Once, they added up to it exactly: if the others ran out of time,
    # closing kcpc.db, the last, was cut short.
    parts = SimpleNamespace(scheduler=None, http=None, db=None)
    for owner in ('scheduler', 'http', 'db'):
        setattr(parts, owner, SimpleNamespace(stop=None, close=None))
    steps = KcpcServices._shutdown_steps(parts)  # type: ignore[arg-type]

    assert [step.description for step in steps][-1] == 'close the database'
    assert shutdown.time_limit_of(steps) < tle_main.KCPC_SHUTDOWN_TIME_LIMIT


async def test_the_error_that_ended_the_run_is_logged_before_a_hard_exit(
    db_path: Path,
    steps: Steps,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Such as a TLE extension that failed to load: once, the hard exit after a
    # failed close lost the reason the bot stopped.
    exits: list[int] = []
    monkeypatch.setattr(shutdown, 'hard_exit', exits.append)
    steps.trouble['close the Codeforces connection'] = 'fails'
    failed_start = RuntimeError('extension failed to load')
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)
        bot._exit_on_failed_close = True

        await bot.__aexit__(RuntimeError, failed_start, None)
        steps.trouble.clear()

    assert exits == [1]
    [record] = [
        r for r in caplog.records if r.getMessage() == 'The bot stopped on this error'
    ]
    assert record.exc_info is not None and record.exc_info[1] is failed_start


async def test_an_error_discord_py_closes_the_bot_on_is_logged_before_a_hard_exit(
    db_path: Path,
    steps: Steps,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # discord.py closes the bot itself after a fatal gateway close, from the
    # block that handles it, before its own exit runs.
    exits: list[int] = []
    monkeypatch.setattr(shutdown, 'hard_exit', exits.append)
    steps.trouble['close the Codeforces connection'] = 'fails'
    fatal = RuntimeError('gateway closed with 4004')
    async with booted(db_path) as bot:
        attach_the_rest(bot, steps)
        bot._exit_on_failed_close = True

        try:
            raise fatal
        except RuntimeError:
            await bot.close()
        steps.trouble.clear()

    assert exits == [1]
    [record] = [
        r for r in caplog.records if r.getMessage() == 'The bot stopped on this error'
    ]
    assert record.exc_info is not None and record.exc_info[1] is fatal
