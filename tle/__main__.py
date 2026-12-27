import argparse
import asyncio
import logging
import os
import sys
from os import environ
from typing import TYPE_CHECKING, Any

import discord
import matplotlib
import seaborn as sns
from discord import app_commands
from discord.ext import commands

from tle import constants, extensions
from tle.access.cog import Access
from tle.access.context import TLEContext
from tle.access.help import Help
from tle.access.service import AccessService, AccessTree
from tle.access.slash import apply_visibility
from tle.config import Settings
from tle.kcpc.core.backups import Backups
from tle.kcpc.core.clock import SystemClock
from tle.kcpc.core.db import Database
from tle.kcpc.core.errors import ConfigError, MigrationError
from tle.util import (
    codeforces_api as cf,
    codeforces_common as cf_common,
    db,
    discord_common,
    private_files,
    shutdown,
    tasks,
)
from tle.util.cache import CacheSystem
from tle.util.events import EventSystem

if TYPE_CHECKING:
    from tle.kcpc.services import KcpcServices

logger = logging.getLogger(__name__)

# The time the backups and KCPC each have to stop as the bot closes; every
# other step has shutdown.STEP_TIME_LIMIT. The backups wait for a copy in
# progress rather than cancel it: one that takes longer is left running, and
# ends with the process (its .partial file is removed by the next copy). KCPC's
# own steps together have less (see KcpcServices.shutdown), so that its last
# one, closing kcpc.db, is never cut short.
BACKUPS_STOP_TIME_LIMIT = 15.0
KCPC_SHUTDOWN_TIME_LIMIT = 15.0


# Why setup() could not open the log file, so that the bot logs only to the
# console; None if it could. Reported by warn_of_public_data.
_log_file_problem: str | None = None


def setup() -> None:
    global _log_file_problem
    # What the bot creates from here on, only its account may use: the
    # databases, the logs and anything else under data/.
    os.umask(private_files.PRIVATE_UMASK)
    private_files.make_private_folders(constants.DATA_DIRS)
    private_files.make_private_files(private_files.log_files(constants.LOG_FILE_PATH))

    # Logging to the console, and to a file started afresh each day.
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    try:
        handlers.append(
            # At each midnight UTC, whenever the bot started: 'D' counts 24
            # hours from the file's last write, so a bot restarted daily
            # never rotated, and on the data volume the file would only grow.
            private_files.PrivateTimedRotatingFileHandler(
                constants.LOG_FILE_PATH, when='midnight', backupCount=3, utc=True
            )
        )
    except OSError as exc:
        # As when data/ belongs to another account, so data/logs couldn't be
        # made: a bot that ran before the logs moved there still starts.
        _log_file_problem = str(exc)
    logging.basicConfig(
        format='{asctime}:{levelname}:{name}:{message}',
        style='{',
        datefmt='%d-%m-%Y %H:%M:%S',
        level=logging.INFO,
        handlers=handlers,
    )

    # matplotlib and seaborn
    matplotlib.rcParams['figure.figsize'] = 7.0, 3.5
    sns.set()
    options = {
        'axes.edgecolor': '#A0A0C5',
        'axes.spines.top': False,
        'axes.spines.right': False,
    }
    sns.set_style('darkgrid', options)


def strtobool(value: str) -> bool:
    """
    Convert a string representation of truth to true (1) or false (0).

    True values are y, yes, t, true, on and 1; false values are n, no, f,
    false, off and 0. Raises ValueError if val is anything else.
    """
    value = value.lower()
    if value in ('y', 'yes', 't', 'true', 'on', '1'):
        return True
    if value in ('n', 'no', 'f', 'false', 'off', '0'):
        return False
    raise ValueError(f'Invalid truth value {value!r}.')


def warn_of_unusable_developer_role() -> None:
    """Repeat tle.constants' warning that ``TLE_DEVELOPER`` isn't a role ID.

    tle.constants reads the setting on import, before logging is set up, so
    its own warning reaches neither the log file nor the log channel.
    """
    value = environ.get('TLE_DEVELOPER', '').strip()
    if value and constants.TLE_DEVELOPER is None:
        logging.warning(
            f'TLE_DEVELOPER must be a role ID, not {value!r}, so it is ignored'
        )


def warn_of_public_data() -> None:
    """Warn of each data folder or log file that other accounts may use, and
    of a log file setup() could not open.

    setup() makes them private where it can; one owned by another account
    keeps its mode. Logged once the log channel is listening.
    """
    if _log_file_problem is not None:
        logging.warning(
            f'The bot logs only to the console: it could not open '
            f'{constants.LOG_FILE_PATH} ({_log_file_problem}). Let the account '
            'the bot runs as create it.'
        )
    paths = [
        *constants.DATA_DIRS,
        *private_files.log_files(constants.LOG_FILE_PATH),
    ]
    for path, mode in private_files.public_paths(paths):
        logging.warning(
            f'{path} has mode {mode:04o}, so other accounts on this machine may '
            'be able to read it, and the bot could not change that. Give it to '
            'the account the bot runs as.'
        )


async def _count_calls_as_command(ctx: commands.Context) -> None:
    """The bot's before-invoke hook, run for prefix and slash commands alike
    in the command's own task: its Codeforces calls, and those it makes
    through gather, count as a command's (see cf.calls_from_command).
    """
    cf.calls_from_command()


class ServiceNotReady(AttributeError):
    """A service of the bot used before the bot set it up. An
    ``AttributeError``, so ``getattr(bot, name, None)`` still gives None, as
    it did when the bot had no such attribute yet.
    """


class TLEBot(commands.Bot):
    """The bot: TLE's cogs, KCPC's features, and the access rules over them.

    The access service checks every command, prefix or slash, before it runs,
    and its command tree checks every slash command and autocomplete first.
    /help and /access belong to the bot itself rather than to an extension,
    so DISABLED_EXTENSIONS never turns them off.
    """

    def __init__(
        self,
        nodb: bool,
        settings: Settings,
        *,
        exit_on_failed_close: bool = False,
        **kwargs: Any,
    ) -> None:
        """``exit_on_failed_close``: if a step of ``close`` fails, end the
        process at once, with code 1, as it would otherwise keep running.
        """
        super().__init__(
            # /help, from the Help cog, takes the place of discord.py's help.
            help_command=None,
            tree_cls=AccessTree,
            # A message pings the members it names, unless it says otherwise,
            # but never @everyone, a role, or the author of a message it
            # replies to.
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=False
            ),
            # Slash commands work in servers alone, and the bot is installed
            # in servers, never on a member's account.
            allowed_contexts=app_commands.AppCommandContext(
                guild=True, dm_channel=False, private_channel=False
            ),
            allowed_installs=app_commands.AppInstallationType(guild=True, user=False),
            **kwargs,
        )
        self.nodb: bool = nodb
        self.settings: Settings = settings
        self.kcpc: KcpcServices | None = None
        # The daily copies of the databases; None under --nodb, or if they
        # failed to start.
        self.backups: Backups | None = None
        self.oauth_server: Any = None
        self.oauth_state_store: Any = None
        self.access = AccessService(self, allowed_guilds=settings.allowed_guild_ids)
        self.add_check(self.access.check)
        # A command's Codeforces calls are refused once the queue is long.
        self.before_invoke(_count_calls_as_command)
        self.add_listener(discord_common.bot_error_handler, name='on_command_error')
        self._started = False
        self._presence_task: asyncio.Task[None] | None = None
        # The close, once begun, and whether its every step finished.
        self._exit_on_failed_close = exit_on_failed_close
        self._shutdown: asyncio.Task[None] | None = None
        self.closed_cleanly: bool | None = None
        # The error that ended the bot's run, if one did, such as a failed
        # start: logged before a hard exit, which would lose it.
        self._exit_error: BaseException | None = None
        # The user database, the Codeforces caches and the event system, which
        # cf_common.initialize sets: None until then, and reading one raises
        # ServiceNotReady, which close() and getattr(bot, name, None) allow
        # for. A cog asks for the event system so, and listens only once it
        # is set up.
        self._user_db: db.UserDbConn | None = None
        self._cf_cache: CacheSystem | None = None
        self._event_sys: EventSystem | None = None

    @property
    def user_db(self) -> db.UserDbConn:
        """The user database. ``ServiceNotReady`` before setup."""
        if self._user_db is None:
            raise ServiceNotReady('The user database is used before it is set up')
        return self._user_db

    @user_db.setter
    def user_db(self, user_db: db.UserDbConn) -> None:
        self._user_db = user_db

    @user_db.deleter
    def user_db(self) -> None:
        # Not set up again, as before setup; a test's patch undoes itself so.
        self._user_db = None

    @property
    def cf_cache(self) -> CacheSystem:
        """The Codeforces caches. ``ServiceNotReady`` before setup."""
        if self._cf_cache is None:
            raise ServiceNotReady(
                'The Codeforces caches are used before they are set up'
            )
        return self._cf_cache

    @cf_cache.setter
    def cf_cache(self, cf_cache: CacheSystem) -> None:
        self._cf_cache = cf_cache

    @cf_cache.deleter
    def cf_cache(self) -> None:
        self._cf_cache = None  # not set up again, as for user_db

    @property
    def event_sys(self) -> EventSystem:
        """The events the cogs announce and listen for. ``ServiceNotReady``
        before setup.
        """
        if self._event_sys is None:
            raise ServiceNotReady('The event system is used before it is set up')
        return self._event_sys

    @event_sys.setter
    def event_sys(self, event_sys: EventSystem) -> None:
        self._event_sys = event_sys

    @event_sys.deleter
    def event_sys(self) -> None:
        self._event_sys = None  # not set up again, as for user_db

    async def get_context(
        self,
        origin: discord.Message | discord.Interaction,
        /,
        *,
        cls: type | None = None,
    ) -> commands.Context:
        # A hybrid command's slash form gets its context here too.
        return await super().get_context(origin, cls=cls or TLEContext)

    async def is_owner(self, user: discord.abc.User, /) -> bool:
        """Whether ``user`` owns the bot, as the access rules count owners.

        It never asks Discord: the owners are found as the bot starts up, and
        if that fails, an owner's command looks again, at most every few
        minutes.
        """
        return self.access.is_owner(user)

    async def setup_hook(self) -> None:
        enabled, unknown = extensions.select(
            extensions.discover(), self.settings.disabled_extensions
        )
        # First, so that problems while starting up reach the log channel.
        if enabled and enabled[0].name == extensions.LOGGING_EXTENSION:
            await self.load_extension(enabled.pop(0).module)
        for token in unknown:
            logging.warning(
                f'Ignoring unknown extension {token!r} in DISABLED_EXTENSIONS'
            )
        warn_of_unusable_developer_role()
        warn_of_public_data()
        # Imported only now, after setup(): its font for member names takes
        # its size from seaborn's settings when it is made.
        from tle.util import graph_common

        graph_common.warn_of_missing_cjk_font()
        await cf_common.initialize(self, self.nodb)
        await self._start_access()
        kcpc_enabled = any(ext.family == extensions.KCPC_FAMILY for ext in enabled)
        if kcpc_enabled and not await self._start_kcpc():
            enabled = [ext for ext in enabled if ext.family != extensions.KCPC_FAMILY]
        self._start_backups()
        for extension in enabled:
            if extension.family == extensions.KCPC_FAMILY:
                await self._load_kcpc_extension(extension)
            else:
                # As before KCPC, a TLE extension that fails to load stops the bot.
                await self.load_extension(extension.module)
        logging.info(f'Cogs loaded: {", ".join(self.cogs)}')
        if constants.OAUTH_CONFIGURED:
            from tle.util.oauth import OAuthServer, OAuthStateStore

            self.oauth_state_store = OAuthStateStore()
            self.oauth_server = OAuthServer(
                self, self.oauth_state_store, constants.OAUTH_SERVER_PORT
            )
            await self.oauth_server.start()
            logging.info('OAuth callback server started')
        await self._finish_access()
        await self.tree.sync()
        logging.info('Slash commands synced')

    async def _start_access(self) -> None:
        """Load every server's access settings, and add /access and /help.

        Under --nodb the user database refuses every call, so the settings are
        kept in memory alone.
        """
        self.access.use_user_db(None if self.nodb else self.user_db)
        await self.access.load()
        await self.add_cog(Access(self))
        await self.add_cog(Help(self))

    async def _finish_access(self) -> None:
        """Once every command is in: find the bot's owners, report commands
        without a rule, and keep staff commands out of members' slash lists.

        The slash pass must run again before any later sync, should an
        extension ever be loaded after this.
        """
        try:
            await self.access.resolve_owners()
        except Exception:
            # It logs its own failures; this is a second safety.
            logging.exception("Could not find the bot's owners")
        self.access.report_unruled(self.walk_commands())
        apply_visibility(self)

    async def on_ready(self) -> None:
        """Once connected for the first time: name the servers that
        ALLOWED_GUILD_IDS doesn't list, warn about staff roles given by name,
        and start showing a status. Later reconnects change nothing.
        """
        if self._started:
            return
        self._started = True
        self._report_unlisted_guilds()
        self.access.report_staff_roles(self.guilds)
        self._presence_task = asyncio.create_task(discord_common.presence(self))

    def _report_unlisted_guilds(self) -> None:
        """Log the servers the bot is in that ALLOWED_GUILD_IDS doesn't list.

        The bot stays in them, so that a mistake in the setting can't make it
        leave the club's server, but does nothing there: it ignores commands,
        and its background work skips them (``discord_common.bot_works_in``).
        """
        unlisted = [
            guild for guild in self.guilds if not self.access.guild_allowed(guild.id)
        ]
        if unlisted:
            names = ', '.join(f'{guild.name} ({guild.id})' for guild in unlisted)
            logging.warning(
                'ALLOWED_GUILD_IDS does not list these servers, so the bot '
                'ignores commands there and does no background work there: no '
                'reminders, rank updates, starboard reposts or KCPC posts. Their '
                'settings are kept, and a rated virtual contest already running '
                f'there finishes: {names}'
            )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Leave a server that ALLOWED_GUILD_IDS doesn't list, as it joins."""
        if self.access.guild_allowed(guild.id):
            return
        logging.warning(
            f'Leaving the server {guild.name} ({guild.id}), which '
            'ALLOWED_GUILD_IDS does not list'
        )
        try:
            await guild.leave()
        except discord.HTTPException as exc:
            logging.warning(f'Could not leave the server {guild.id}: {exc}')

    async def _start_kcpc(self) -> bool:
        """Start the KCPC services; False if KCPC can't run this time."""
        if self.nodb:
            logging.info('KCPC is disabled with --nodb')
            return False
        try:
            # Imported here, so that a KCPC module that fails to import is
            # logged below like any other failure to build the services.
            from tle.kcpc import bootstrap

            self.kcpc = await bootstrap.build_services(self, self.settings)
        except Exception:
            logging.exception(
                'KCPC failed to start; KCPC extensions will not be loaded'
            )
            return False
        return True

    def _start_backups(self) -> None:
        """Copy user.db every day, and kcpc.db if KCPC runs.

        The first copies come once the bot is ready. If the backups can't
        start, the bot carries on without them, and says so.
        """
        if self.nodb:
            return
        databases: list[Database] = [self.user_db.database]
        if self.kcpc is not None:
            databases.append(self.kcpc.db)
        try:
            backups = Backups(databases, SystemClock(), ready=self.wait_until_ready)
            backups.start()
        except Exception:
            logging.exception(
                'Backups failed to start; the databases will not be copied'
            )
            return
        self.backups = backups

    async def _load_kcpc_extension(self, extension: extensions.Extension) -> None:
        """Load a KCPC extension; if that fails, log why and carry on without it.

        A broken KCPC extension must not take TLE down with it. KCPC's services
        keep running even if no KCPC extension loads: their reconcile job still
        settles the posts left unconfirmed when the bot last stopped.
        """
        try:
            await self.load_extension(extension.module)
        except Exception:
            # Not only commands.ExtensionError: importlib.util.find_spec raises
            # a missing parent package's import error as it is. discord.py has
            # already removed the extension's cogs, commands and listeners;
            # what a failed cog_load started is its own to undo (see KcpcCog).
            logging.exception(
                f'KCPC extension {extension.name} failed to load; '
                'the bot carries on without it'
            )

    async def close(self) -> None:
        """Close the bot in steps that don't depend on each other (see
        ``_close_steps``), each within a time limit: one that fails or runs
        out of time is logged, and the rest still run. Calling it again, or
        while it runs, waits for the same close.
        """
        if self._shutdown is None:
            # discord.py begins the close itself after a fatal error, such as
            # a gateway close for a reset token, from the block that handles
            # it: kept for the log, as a hard exit would lose it.
            handling = sys.exc_info()[1]
            if handling is not None and not isinstance(
                handling, asyncio.CancelledError
            ):
                self._exit_error = handling
            self._shutdown = asyncio.create_task(self._shut_down(), name='TLE close')
        await asyncio.shield(self._shutdown)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        # discord.py's own waits only for its part of a close begun
        # elsewhere, such as by ;meta kill: the rest of it would be cancelled
        # as the event loop ends. This waits for every step.
        if (
            exc is not None
            and self._exit_error is None
            and not isinstance(exc, asyncio.CancelledError)
        ):
            self._exit_error = exc
        await self.close()

    async def _shut_down(self) -> None:
        self.closed_cleanly = await shutdown.run_steps(
            self._close_steps(), logger=logger, what='Shutdown'
        )
        if not self.closed_cleanly and self._exit_on_failed_close:
            # What is still open, such as a database's thread, would keep the
            # process running.
            if self._exit_error is not None:
                # Nothing else will report it.
                logger.error('The bot stopped on this error', exc_info=self._exit_error)
            logger.error('The bot did not close cleanly, so it exits now.')
            shutdown.hard_exit(1)

    def _close_steps(self) -> list[shutdown.Step]:
        """The steps of ``close``, in order: TLE's tasks; the backups and
        KCPC, while the databases are still open, so that a copy in progress
        can end; the OAuth server; the Discord connection, which unloads the
        cogs; the Codeforces connection; then the databases.
        """
        steps = [shutdown.Step("stop TLE's tasks", self._stop_tasks)]
        if self.backups is not None:
            steps.append(
                shutdown.Step(
                    'stop the backups', self.backups.stop, BACKUPS_STOP_TIME_LIMIT
                )
            )
        if self.kcpc is not None:
            steps.append(
                shutdown.Step(
                    'shut KCPC down', self.kcpc.shutdown, KCPC_SHUTDOWN_TIME_LIMIT
                )
            )
        if self.oauth_server is not None:
            steps.append(shutdown.Step('stop the OAuth server', self.oauth_server.stop))
        steps.append(shutdown.Step('close the Discord connection', super().close))
        steps.append(shutdown.Step('close the Codeforces connection', cf.close))
        # Either may be missing, if the bot closes before it was set up.
        try:
            user_db = self._user_db
            close_user_db = None if user_db is None else user_db.close
        except db.DatabaseDisabledError:
            close_user_db = None  # --nodb
        if close_user_db is not None:
            steps.append(shutdown.Step('close user.db', close_user_db))
        if self._cf_cache is not None:
            steps.append(shutdown.Step('close cache.db', self._cf_cache.conn.close))
        return steps

    async def _stop_tasks(self) -> None:
        presence = self._presence_task
        if presence is not None and not presence.done():
            presence.cancel()
            await asyncio.wait({presence})
        await tasks.stop_all()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--nodb', action='store_true')
    args = parser.parse_args()

    token = environ.get('BOT_TOKEN')
    if not token:
        logging.error('Token required')
        return

    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        logging.error(f'Invalid configuration: {exc}')
        return

    allow_self_register = environ.get('ALLOW_DUEL_SELF_REGISTER')
    if allow_self_register:
        constants.ALLOW_DUEL_SELF_REGISTER = strtobool(allow_self_register)

    setup()

    intents = discord.Intents.default()
    intents.members = True
    intents.message_content = True

    bot = TLEBot(
        nodb=args.nodb,
        settings=settings,
        exit_on_failed_close=True,
        command_prefix=commands.when_mentioned_or(';'),
        intents=intents,
    )
    try:
        bot.run(token)
    except MigrationError as exc:
        # user.db or cache.db can't be brought up to date: a newer bot made
        # it, or a migration failed. The message names the file; a failure
        # comes with its cause. The bot stops, reporting a failure.
        logging.error(f'Cannot open a database: {exc}', exc_info=exc.__cause__)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
