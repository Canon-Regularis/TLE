"""Tests for tle.__main__: how the bot stops when a database can't open, and
how it counts a command's Codeforces calls."""

import asyncio
import logging
from types import SimpleNamespace

import discord
import pytest
from discord.ext import commands

from tle import __main__ as tle_main
from tle.config import Settings
from tle.kcpc.core.errors import MigrationError
from tle.util import codeforces_api as cf

NEWER = (
    'The database data/db/user.db has schema version 3, newer than this code '
    '(version 2); refusing to start.'
)


def refusing_bot(error: MigrationError) -> type:
    """A bot whose start can't open a database, with ``error``."""

    class RefusingBot:
        def __init__(self, **options: object) -> None:
            pass

        def run(self, token: str) -> None:
            raise error

    return RefusingBot


@pytest.fixture
def start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('sys.argv', ['tle'])
    monkeypatch.setenv('BOT_TOKEN', 'token')
    monkeypatch.setattr(
        tle_main, 'Settings', SimpleNamespace(from_env=lambda: object())
    )
    monkeypatch.setattr(tle_main, 'setup', lambda: None)


@pytest.mark.usefixtures('start')
def test_a_database_newer_than_the_code_stops_the_bot_saying_why(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(tle_main, 'TLEBot', refusing_bot(MigrationError(NEWER)))

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as stopped:
        tle_main.main()

    assert stopped.value.code == 1
    # One line, naming the file and both versions, without a traceback.
    [record] = caplog.records
    assert record.getMessage() == f'Cannot open a database: {NEWER}'
    assert record.exc_info is None


@pytest.mark.usefixtures('start')
def test_a_failed_migration_stops_the_bot_with_its_cause(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cause = RuntimeError('disk I/O error')
    error = MigrationError('Migration 2 (x) of data/db/user.db failed: disk I/O error')
    error.__cause__ = cause
    monkeypatch.setattr(tle_main, 'TLEBot', refusing_bot(error))

    with caplog.at_level(logging.ERROR), pytest.raises(SystemExit) as stopped:
        tle_main.main()

    assert stopped.value.code == 1
    [record] = caplog.records
    assert record.getMessage() == f'Cannot open a database: {error}'
    assert record.exc_info is not None and record.exc_info[1] is cause


@pytest.mark.usefixtures('start')
def test_the_bot_ends_the_process_if_it_fails_to_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A database left open keeps its thread, and the process, running.
    made: list[dict[str, object]] = []

    class Bot:
        def __init__(self, **options: object) -> None:
            made.append(options)

        def run(self, token: str) -> None:
            pass

    monkeypatch.setattr(tle_main, 'TLEBot', Bot)

    tle_main.main()

    [options] = made
    assert options['exit_on_failed_close'] is True


async def test_the_bot_counts_a_command_s_codeforces_calls_as_a_command_s() -> None:
    # Then a call that would wait long for Codeforces is refused, rather than
    # held while members queue more.
    bot = tle_main.TLEBot(
        nodb=True,
        settings=Settings(),
        command_prefix=';',
        intents=discord.Intents.none(),
    )

    @commands.command()
    async def ask(ctx: commands.Context) -> None:
        pass

    async def run() -> bool:
        assert not cf._from_a_command()
        # As discord.py's prepare runs them, for prefix and slash alike.
        await ask.call_before_hooks(SimpleNamespace(bot=bot))  # type: ignore[arg-type]
        return cf._from_a_command()

    assert await asyncio.create_task(run()) is True
