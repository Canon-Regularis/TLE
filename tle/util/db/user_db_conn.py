from contextlib import AbstractAsyncContextManager
from typing import Any, cast

from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations import open_database
from tle.util.db import user_migrations
from tle.util.db.user._base import (
    DatabaseDisabledError as DatabaseDisabledError,
    UserDbError as UserDbError,
    _NamedRowDatabase as _NamedRowDatabase,
    _expect_one as _expect_one,
    namedtuple_factory as namedtuple_factory,
)
from tle.util.db.user.access_settings import AccessSettingsRepo
from tle.util.db.user.bot_roles import BotRoleRepo
from tle.util.db.user.duels import (
    DUEL_EXPIRY_TIME as DUEL_EXPIRY_TIME,
    ChallengeReceived as ChallengeReceived,
    ChallengeSent as ChallengeSent,
    DrawableDuel as DrawableDuel,
    Duel as Duel,
    DuelRepo,
    DuelType as DuelType,
    DuelWin as DuelWin,
    Duelist as Duelist,
    DuelistBusyError as DuelistBusyError,
    FinishedDuel as FinishedDuel,
    OfficialDuelResult as OfficialDuelResult,
    OngoingDuel as OngoingDuel,
    OngoingDuelLine as OngoingDuelLine,
    PendingChallenge as PendingChallenge,
    PendingExpiry as PendingExpiry,
    RecentDuel as RecentDuel,
    Winner as Winner,
)
from tle.util.db.user.gitgud import (
    ActiveChallenge as ActiveChallenge,
    Gitgud as Gitgud,
    GitgudRepo,
    GitlogEntry as GitlogEntry,
    Gudgitter as Gudgitter,
)
from tle.util.db.user.handles import (
    MASS_INACTIVE_MIN as MASS_INACTIVE_MIN,
    HandleRepo,
    MemberAccount as MemberAccount,
    StatusChange as StatusChange,
    TooManyInactiveError as TooManyInactiveError,
    UniqueConstraintFailed as UniqueConstraintFailed,
    too_many_inactive as too_many_inactive,
)
from tle.util.db.user.rank_updates import RankUpdateRepo
from tle.util.db.user.rated_vcs import (
    DEFAULT_VC_RATING as DEFAULT_VC_RATING,
    RatedVC as RatedVC,
    RatedVcBusyError as RatedVcBusyError,
    RatedVcLeave as RatedVcLeave,
    RatedVcMember as RatedVcMember,
    RatedVcRepo,
    RatedVcResult as RatedVcResult,
    RatedVcRow as RatedVcRow,
    ResultsPost as ResultsPost,
    VcRatingPoint as VcRatingPoint,
)
from tle.util.db.user.referrals import (
    REFERRAL_WINDOW as REFERRAL_WINDOW,
    Referral as Referral,
    ReferralClaim as ReferralClaim,
    ReferralRepo,
)
from tle.util.db.user.reminders import (
    ReminderRepo,
    ReminderSettings as ReminderSettings,
)
from tle.util.db.user.starboard import StarboardRepo


class UserDbConn:
    """The bot's data about members and servers, in one SQLite file.

    It opens the file and holds each feature's repository, which has that
    feature's SQL (``user_db.duels``, ``user_db.rated_vcs`` and so on). Each
    of their methods is atomic: a change of several statements, with the
    check it depends on, runs in one transaction. ``transaction()`` groups
    several calls into one.
    """

    def __init__(self, dbfile: str) -> None:
        self.db_file = dbfile
        self._db: Database | None = None
        # Each feature's SQL, on the database connected now.
        self.access_settings = AccessSettingsRepo(lambda: self.database)
        self.bot_roles = BotRoleRepo(lambda: self.database)
        self.duels = DuelRepo(lambda: self.database)
        self.gitgud = GitgudRepo(lambda: self.database)
        self.handles = HandleRepo(lambda: self.database)
        self.rank_updates = RankUpdateRepo(lambda: self.database)
        self.rated_vcs = RatedVcRepo(lambda: self.database)
        self.referrals = ReferralRepo(lambda: self.database)
        self.reminders = ReminderRepo(lambda: self.database)
        self.starboard = StarboardRepo(lambda: self.database)

    @property
    def database(self) -> _NamedRowDatabase:
        assert self._db is not None, 'Database not connected. Call connect() first.'
        return cast(_NamedRowDatabase, self._db)  # whose rows are named tuples

    def transaction(self) -> AbstractAsyncContextManager[_NamedRowDatabase]:
        """One transaction for the calls in the block: all of them or none.

        Every other task waits meanwhile, so keep Discord and Codeforces out
        of it, and never await a task that uses the database (see
        ``Database.transaction``).
        """
        return cast(
            AbstractAsyncContextManager[_NamedRowDatabase],
            self.database.transaction(),  # which gives the database itself
        )

    async def connect(self) -> None:
        """Open the database, bringing its schema up to date first (see
        ``user_migrations``); an upgrade backs the file up next to itself.
        """
        self._db = await open_database(
            self.db_file,
            user_migrations.MIGRATIONS,
            name='TLE user database',
            synchronous='NORMAL',
            foreign_keys=False,
            row_factory=namedtuple_factory,
        )

    # Members' handles: their repository's methods that the KCPC bridge
    # (tle/kcpc/bot/codeforces_links.py) reads, here too, as it reaches the
    # bot's user_db without importing tle.util.db (see its fake in KCPC's
    # tests).

    async def get_handle(self, user_id: int, guild_id: int) -> str | None:
        return await self.handles.get_handle(user_id, guild_id)

    async def get_user_id(self, handle: str, guild_id: int) -> int | None:
        return await self.handles.get_user_id(handle, guild_id)

    async def get_handles_for_guild(self, guild_id: int) -> list[tuple[int, str]]:
        return await self.handles.get_handles_for_guild(guild_id)

    # The roles the bot gives, the access settings and the rated vc channel:
    # their repositories' methods, here too for tle/access and
    # tle/util/bot_roles, which take any object that has them (see their
    # fakes) and don't depend on TLE's bot.

    async def get_bot_roles(self, guild_id: int) -> dict[str, int]:
        return await self.bot_roles.get_bot_roles(guild_id)

    async def set_bot_role(self, guild_id: int, key: str, role_id: int) -> None:
        await self.bot_roles.set_bot_role(guild_id, key, role_id)

    async def adopt_bot_role(self, guild_id: int, key: str, role_id: int) -> int:
        return await self.bot_roles.adopt_bot_role(guild_id, key, role_id)

    async def clear_bot_role(self, guild_id: int, key: str) -> int:
        return await self.bot_roles.clear_bot_role(guild_id, key)

    async def get_all_access_settings(self) -> list[tuple[int, str]]:
        return await self.access_settings.get_all_access_settings()

    async def set_access_settings(self, guild_id: int, settings: str) -> None:
        await self.access_settings.set_access_settings(guild_id, settings)

    async def get_rated_vc_channel(self, guild_id: int) -> int | None:
        return await self.rated_vcs.get_rated_vc_channel(guild_id)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()


class DummyUserDbConn(UserDbConn):
    """The user database under --nodb: any use raises
    ``DatabaseDisabledError``. A ``UserDbConn`` to the type checker, as the
    bot's user_db is one.
    """

    def __init__(self) -> None:
        pass  # nothing to open

    def __getattribute__(self, item: str) -> Any:
        raise DatabaseDisabledError
