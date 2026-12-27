"""Tests for tle.__main__: how the bot stops when a database can't open, how
it counts a command's Codeforces calls, and how setup() keeps the data folder
and the logs private."""

import asyncio
import logging
import os
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import discord
import matplotlib
import pytest
from discord.ext import commands

from tle import __main__ as tle_main, constants
from tle.config import Settings
from tle.kcpc.core.errors import MigrationError
from tle.util import (
    codeforces_api as cf,
    db,
    private_files,
)
from tle.util.cache import CacheSystem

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


def _unset_bot() -> tle_main.TLEBot:
    """A bot before setup."""
    return tle_main.TLEBot(
        nodb=True,
        settings=Settings(),
        command_prefix=';',
        intents=discord.Intents.none(),
    )


async def test_the_bot_s_services_are_not_ready_before_setup() -> None:
    bot = _unset_bot()

    with pytest.raises(tle_main.ServiceNotReady, match='before it is set up'):
        bot.user_db  # noqa: B018
    with pytest.raises(tle_main.ServiceNotReady, match='before they are set up'):
        bot.cf_cache  # noqa: B018
    with pytest.raises(tle_main.ServiceNotReady, match='before it is set up'):
        bot.event_sys  # noqa: B018
    # An AttributeError, so code that asks with getattr still finds none, as
    # the cogs ask for the event system before they listen.
    assert getattr(bot, 'user_db', None) is None
    assert getattr(bot, 'cf_cache', None) is None
    assert getattr(bot, 'event_sys', None) is None


async def test_the_bot_s_services_are_those_set_until_deleted() -> None:
    bot = _unset_bot()
    user_db = db.DummyUserDbConn()
    cache = cast(CacheSystem, SimpleNamespace())

    bot.user_db = user_db
    bot.cf_cache = cache

    assert bot.user_db is user_db
    assert bot.cf_cache is cache
    del bot.user_db
    del bot.cf_cache
    assert getattr(bot, 'user_db', None) is None
    assert getattr(bot, 'cf_cache', None) is None


async def test_a_patched_service_is_unset_again_when_the_patch_is_undone() -> None:
    bot = _unset_bot()
    patch = pytest.MonkeyPatch()
    patch.setattr(bot, 'cf_cache', SimpleNamespace(), raising=False)

    patch.undo()  # deletes it, as it wasn't there

    assert getattr(bot, 'cf_cache', None) is None


def _steps(bot: tle_main.TLEBot) -> list[str]:
    return [step.description for step in bot._close_steps()]


async def test_a_bot_closed_before_setup_closes_no_database() -> None:
    steps = _steps(_unset_bot())

    assert 'close user.db' not in steps
    assert 'close cache.db' not in steps
    assert 'close the Discord connection' in steps


async def test_a_bot_closes_the_databases_it_set_up() -> None:
    bot = _unset_bot()
    bot.user_db = cast(db.UserDbConn, SimpleNamespace(close=lambda: None))
    bot.cf_cache = cast(
        CacheSystem, SimpleNamespace(conn=SimpleNamespace(close=lambda: None))
    )

    assert _steps(bot)[-2:] == ['close user.db', 'close cache.db']


async def test_under_nodb_the_bot_closes_no_user_database() -> None:
    bot = _unset_bot()
    bot.user_db = db.DummyUserDbConn()

    assert 'close user.db' not in _steps(bot)


def test_under_nodb_the_user_database_is_typed_as_one_and_refuses_every_use() -> None:
    user_db = db.DummyUserDbConn()

    assert isinstance(user_db, db.UserDbConn)
    with pytest.raises(db.DatabaseDisabledError):
        user_db.get_handle  # noqa: B018


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# The handlers each setup() in a test gave the root logger; set aside at once.
made_handlers: list[logging.Handler] = []


def run_setup() -> None:
    """setup(), keeping the handlers it adds off the root logger.

    basicConfig does nothing while the root logger has handlers, as pytest's.
    """
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers.clear()
    try:
        tle_main.setup()
        made_handlers.extend(root.handlers)
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


@pytest.fixture
def in_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Run setup() in an empty folder, and undo what it does to the process:
    the umask, the root logger's handlers and matplotlib's settings.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tle_main, '_log_file_problem', None)
    umask = os.umask(0o022)
    try:
        with matplotlib.rc_context():
            yield tmp_path
    finally:
        for handler in made_handlers:
            handler.close()
        made_handlers.clear()
        os.umask(umask)


def file_handler() -> private_files.PrivateTimedRotatingFileHandler:
    (handler,) = [
        handler
        for handler in made_handlers
        if isinstance(handler, private_files.PrivateTimedRotatingFileHandler)
    ]
    return handler


def test_the_logs_are_on_the_data_volume() -> None:
    assert constants.LOG_FILE_PATH.is_relative_to(constants.DATA_DIR)
    assert constants.LOGS_DIR == constants.DATA_DIR / 'logs'


def test_only_folders_under_data_are_made() -> None:
    assert constants.DATA_DIR in constants.DATA_DIRS
    assert all(
        folder.is_relative_to(constants.DATA_DIR) for folder in constants.DATA_DIRS
    )


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_setup_makes_the_data_folders_and_the_log_private(in_folder: Path) -> None:
    (in_folder / 'data').mkdir()
    (in_folder / 'data').chmod(0o755)

    run_setup()
    assert len(made_handlers) == 2

    assert [mode(folder) for folder in constants.DATA_DIRS] == [0o700] * len(
        constants.DATA_DIRS
    )
    assert mode(constants.LOG_FILE_PATH) == 0o600
    assert [path.name for path in in_folder.iterdir()] == ['data']
    umask = os.umask(0o022)
    os.umask(umask)
    assert umask == 0o077


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_setup_makes_older_logs_private(in_folder: Path) -> None:
    logs = in_folder / 'data' / 'logs'
    logs.mkdir(parents=True)
    older = [logs / 'tle.log', logs / 'tle.log.2026-12-01']
    for path in older:
        path.write_text('before\n')
        path.chmod(0o644)
    other = logs / 'notes.txt'
    other.write_text('')
    other.chmod(0o644)

    run_setup()

    assert [mode(path) for path in older] == [0o600, 0o600]
    assert older[0].read_text().startswith('before\n')
    assert mode(other) == 0o644


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_each_new_log_file_is_private(in_folder: Path) -> None:
    run_setup()
    # Without the umask setup() sets, as for a tool that never runs it.
    os.umask(0o022)
    handler = file_handler()
    handler.close()
    constants.LOG_FILE_PATH.unlink()

    handler.doRollover()

    assert mode(constants.LOG_FILE_PATH) == 0o600


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_setup_carries_on_when_a_mode_cant_change(
    in_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(target: object, mode: int) -> None:
        raise PermissionError(1, 'Operation not permitted')

    constants.LOGS_DIR.mkdir(parents=True)
    constants.LOG_FILE_PATH.write_text('before\n')
    monkeypatch.setattr(os, 'chmod', refuse)

    run_setup()

    assert constants.LOG_FILE_PATH.read_text().startswith('before\n')


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_data_others_may_read_is_warned_of(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for folder in constants.DATA_DIRS:
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
    constants.DATA_DIR.chmod(0o755)
    # Only the group may read it, not others.
    constants.DB_DIR.chmod(0o750)
    constants.LOG_FILE_PATH.write_text('')
    # Only others may read it, not the group.
    constants.LOG_FILE_PATH.chmod(0o604)
    rotated = constants.LOGS_DIR / 'tle.log.2026-12-01'
    rotated.write_text('')
    rotated.chmod(0o644)

    with caplog.at_level(logging.WARNING):
        tle_main.warn_of_public_data()

    assert [record.getMessage() for record in caplog.records] == [
        'data has mode 0755, so other accounts on this machine may be able to '
        'read it, and the bot could not change that. Give it to the account the '
        'bot runs as.',
        f'{constants.DB_DIR} has mode 0750, so other accounts on this machine may '
        'be able to read it, and the bot could not change that. Give it to the '
        'account the bot runs as.',
        f'{constants.LOG_FILE_PATH} has mode 0604, so other accounts on this '
        'machine may be able to read it, and the bot could not change that. Give '
        'it to the account the bot runs as.',
        f'{rotated} has mode 0644, so other accounts on this machine may be able '
        'to read it, and the bot could not change that. Give it to the account '
        'the bot runs as.',
    ]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_private_data_is_not_warned_of(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    for folder in constants.DATA_DIRS:
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
    constants.LOG_FILE_PATH.write_text('')
    constants.LOG_FILE_PATH.chmod(0o600)

    with caplog.at_level(logging.WARNING):
        tle_main.warn_of_public_data()

    assert caplog.records == []


def test_the_log_files_are_the_log_and_those_rotated_from_it(tmp_path: Path) -> None:
    log = tmp_path / 'tle.log'
    for name in ('tle.log', 'tle.log.2026-12-01', 'tle.logx', 'other.log'):
        (tmp_path / name).write_text('')
    (tmp_path / 'tle.log.d').mkdir()

    assert private_files.log_files(log) == [log, tmp_path / 'tle.log.2026-12-01']
    assert private_files.log_files(tmp_path / 'missing' / 'tle.log') == []


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file modes')
def test_a_log_file_whose_mode_cant_change_rolls_over_once(
    in_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_setup()
    handler = file_handler()

    def refuse(target: object, mode: int) -> None:
        raise PermissionError(1, 'Operation not permitted')

    monkeypatch.setattr(os, 'chmod', refuse)
    handler.rolloverAt = 0  # due now
    # On the root logger, as in the bot, where a warning logged while opening
    # the new file would come back to this handler.
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        logging.getLogger('tle.test').warning('the one record')
    finally:
        root.removeHandler(handler)
    handler.flush()

    lines = constants.LOG_FILE_PATH.read_text().splitlines()
    assert len(lines) == 1
    assert lines[0].endswith(':WARNING:tle.test:the one record')


def test_the_log_rolls_over_at_midnight_utc_keeping_three_days(
    in_folder: Path,
) -> None:
    run_setup()
    handler = file_handler()

    assert (handler.when, handler.utc, handler.backupCount) == ('MIDNIGHT', True, 3)
    # Due at a UTC midnight, within the next day, however recent the file is.
    assert handler.rolloverAt % 86400 == 0
    assert 0 < handler.rolloverAt - time.time() <= 86400


def test_without_its_log_folder_the_bot_logs_to_the_console_and_says_so(
    in_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # As when data/ belongs to another account: its subfolders can't be made.
    mkdir = Path.mkdir

    def refuse_logs(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == constants.LOGS_DIR:
            raise PermissionError(13, 'Permission denied', str(self))
        mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'mkdir', refuse_logs)

    run_setup()

    assert [type(handler) for handler in made_handlers] == [logging.StreamHandler]
    assert constants.DB_DIR.is_dir()
    with caplog.at_level(logging.WARNING):
        tle_main.warn_of_public_data()
    (message,) = [record.getMessage() for record in caplog.records]
    assert message.startswith(
        f'The bot logs only to the console: it could not open '
        f'{constants.LOG_FILE_PATH} ('
    )
    assert message.endswith('). Let the account the bot runs as create it.')


def test_a_log_folder_that_cant_be_listed_has_no_log_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As one another account owns at mode 0700, left by a run as root.
    (tmp_path / 'tle.log').write_text('')
    iterdir = Path.iterdir

    def refuse(self: Path) -> Any:
        if self == tmp_path:
            raise PermissionError(13, 'Permission denied', str(self))
        return iterdir(self)

    monkeypatch.setattr(Path, 'iterdir', refuse)

    assert private_files.log_files(tmp_path / 'tle.log') == []


def test_setup_carries_on_when_the_log_folder_cant_be_listed(
    in_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    iterdir = Path.iterdir

    def refuse_logs(self: Path) -> Any:
        if self == constants.LOGS_DIR:
            raise PermissionError(13, 'Permission denied', str(self))
        return iterdir(self)

    monkeypatch.setattr(Path, 'iterdir', refuse_logs)

    run_setup()
    tle_main.warn_of_public_data()

    assert constants.LOG_FILE_PATH.exists()


def test_the_font_of_plots_is_made_after_setup() -> None:
    # Its size comes from seaborn's settings, which setup() makes, when it
    # is made: so nothing that starting the bot imports may make it sooner.
    found = subprocess.run(
        [
            sys.executable,
            '-c',
            "import sys, tle.__main__; print('tle.util.graph_common' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).resolve().parents[2],
    )

    assert found.stdout.strip() == 'False'
