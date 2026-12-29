"""The schema of user.db, one numbered migration at a time.

Run by ``tle.kcpc.core.migrations``: each migration in one transaction, with
the version it brings the file to. Never edit a released migration: change the
schema by adding a new one.
"""

import logging
import time
from dataclasses import dataclass
from typing import Any

from tle import constants
from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations.base import Migration

logger = logging.getLogger(__name__)


async def _adopt_the_schema(db: Database) -> None:
    """The schema as it was before versions: what a file without a version
    has already, so every statement keeps what is there.

    The one change: the old starboard is copied into the _v1 tables only if
    they don't exist yet. They were made together with that copy, so a file
    that has them has had it, and an empty one means its starboard was
    deleted since.
    """
    had_v1_starboards = await _has_table(db, 'starboard_config_v1')
    await db.execute("""
        CREATE TABLE IF NOT EXISTS user_handle (
            user_id     TEXT,
            guild_id    TEXT,
            handle      TEXT,
            active      INTEGER,
            PRIMARY KEY (user_id, guild_id)
        )
    """)
    await db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS
        ix_user_handle_guild_handle ON user_handle (guild_id, handle)
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS cf_user_cache (
            handle              TEXT PRIMARY KEY,
            first_name          TEXT,
            last_name           TEXT,
            country             TEXT,
            city                TEXT,
            organization        TEXT,
            contribution        INTEGER,
            rating              INTEGER,
            maxRating           INTEGER,
            last_online_time    INTEGER,
            registration_time   INTEGER,
            friend_of_count     INTEGER,
            title_photo         TEXT
        )
    """)
    # One rating for each member, in every server, as gitgud scores are. The
    # server of each duel, and its handles: migration 8.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS duelist(
            "user_id"  INTEGER PRIMARY KEY NOT NULL,
            "rating"   INTEGER NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS duel(
            "id"           INTEGER PRIMARY KEY AUTOINCREMENT,
            "challenger"   INTEGER NOT NULL,
            "challengee"   INTEGER NOT NULL,
            "issue_time"   REAL NOT NULL,
            "start_time"   REAL,
            "finish_time"  REAL,
            "problem_name" TEXT,
            "contest_id"   INTEGER,
            "p_index"      INTEGER,
            "status"       INTEGER,
            "winner"       INTEGER,
            "type"         INTEGER
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS "challenge" (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "user_id" TEXT NOT NULL,
            "issue_time" REAL NOT NULL,
            "finish_time" REAL,
            "problem_name" TEXT NOT NULL,
            "contest_id" INTEGER NOT NULL,
            "p_index" INTEGER NOT NULL,
            "rating_delta" INTEGER NOT NULL,
            "status" INTEGER NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS "user_challenge" (
            "user_id" TEXT,
            "active_challenge_id" INTEGER,
            "issue_time" REAL,
            "score" INTEGER NOT NULL,
            "num_completed" INTEGER NOT NULL,
            "num_skipped" INTEGER NOT NULL,
            PRIMARY KEY ("user_id")
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS "reminder" (
            guild_id TEXT PRIMARY KEY,
            channel_id TEXT,
            role_id TEXT,
            before TEXT
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS rankup (
            guild_id TEXT PRIMARY KEY,
            channel_id TEXT
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS auto_role_update (
            guild_id TEXT PRIMARY KEY
        )
    """)

    # Rated VCs stuff:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS "rated_vcs" (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "contest_id" INTEGER NOT NULL,
            "start_time" REAL,
            "finish_time" REAL,
            "status" INTEGER,
            "guild_id" TEXT
        )
    """)

    # TODO: Do we need to explicitly specify the fk constraint
    #       or just depend on the middleware?
    await db.execute("""
        CREATE TABLE IF NOT EXISTS "rated_vc_users" (
            "vc_id" INTEGER,
            "user_id" TEXT NOT NULL,
            "rating" INTEGER,

            CONSTRAINT fk_vc
            FOREIGN KEY (vc_id)
            REFERENCES rated_vcs (id),

            PRIMARY KEY (vc_id, user_id)
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS rated_vc_settings (
            guild_id TEXT PRIMARY KEY,
            channel_id TEXT
        )
    """)

    await db.execute("""
        CREATE TABLE IF NOT EXISTS starboard_config_v1 (
            guild_id TEXT,
            emoji TEXT,
            channel_id TEXT,
            PRIMARY KEY (guild_id, emoji)
        )
    """)

    # 1b) emoji holds threshold + color
    await db.execute("""
        CREATE TABLE IF NOT EXISTS starboard_emoji_v1 (
            guild_id TEXT,
            emoji TEXT,
            threshold INTEGER,
            color INTEGER,
            PRIMARY KEY (guild_id, emoji)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS starboard_message_v1 (
            original_msg_id TEXT,
            starboard_msg_id TEXT,
            guild_id TEXT,
            emoji TEXT,
            PRIMARY KEY (original_msg_id, emoji)
        )
     """)
    # The channel of each repost, so that it can be deleted with its
    # original; reposts made before it was recorded have none.
    if 'starboard_channel_id' not in {
        row[1] for row in await db.fetchall('PRAGMA table_info(starboard_message_v1)')
    }:
        await db.execute(
            'ALTER TABLE starboard_message_v1 ADD COLUMN starboard_channel_id TEXT'
        )
    # Whether deleting a message deletes its reposts; no row means it does.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS starboard_settings_v1 (
            guild_id TEXT PRIMARY KEY,
            follow_deletes INTEGER NOT NULL
        )
    """)

    # Command access settings: one JSON document per server.
    await db.execute("""
        CREATE TABLE IF NOT EXISTS access_settings (
            guild_id TEXT PRIMARY KEY,
            settings TEXT NOT NULL
        )
    """)

    # === one-time migration from old tables ===
    if await _has_table(db, 'starboard') and not had_v1_starboards:
        for guild_id, channel_id in await db.fetchall(
            'SELECT guild_id, channel_id FROM starboard'
        ):
            await db.execute(
                """
                INSERT OR IGNORE INTO starboard_config_v1 (
                    guild_id, emoji, channel_id
                ) VALUES (?, ?, ?)
                """,
                (guild_id, constants._DEFAULT_STAR, channel_id),
            )
            await db.execute(
                """
                INSERT OR IGNORE INTO starboard_emoji_v1 (
                    guild_id, emoji, threshold, color
                ) VALUES (?, ?, ?, ?)
                """,
                (guild_id, constants._DEFAULT_STAR, 5, constants._DEFAULT_COLOR),
            )

        # lift old messages
        for orig, star, guild_id in await db.fetchall("""
            SELECT
                original_msg_id,
                starboard_msg_id,
                guild_id
            FROM starboard_message
            """):
            await db.execute(
                """
                INSERT OR IGNORE INTO starboard_message_v1 (
                    original_msg_id, starboard_msg_id, guild_id, emoji
                ) VALUES (?, ?, ?, ?)
                """,
                (orig, star, guild_id, constants._DEFAULT_STAR),
            )


async def _has_table(db: Database, name: str) -> bool:
    query = "SELECT 1 AS found FROM sqlite_master WHERE type = 'table' AND name = ?"
    return await db.fetchone(query, (name,)) is not None


async def _has_column(db: Database, table: str, name: str) -> bool:
    query = 'SELECT 1 AS found FROM pragma_table_info(?) WHERE name = ?'
    return await db.fetchone(query, (table, name)) is not None


async def _drop_the_old_starboard_tables(db: Database) -> None:
    """Migration 1 copied them into the _v1 tables; kept, they came back
    whenever a server's last starboard was deleted.
    """
    await db.execute('DROP TABLE IF EXISTS starboard')
    await db.execute('DROP TABLE IF EXISTS starboard_message')


# What the triggers of migration 3 abort with, which the code looks for. Part of
# that migration, so never change them: files already have them.
DUEL_BUSY = 'duel: a member is already in a pending or ongoing duel'
RATED_VC_BUSY = (
    'rated_vc_users: a member is already in an ongoing rated virtual contest'
)


async def _index_the_lookups(db: Database) -> None:
    """Indexes for the lookups that scanned a table, and triggers that refuse a
    second pending or ongoing duel, or ongoing rated vc, for one member.

    The statuses are written as numbers, as they were then: a duel is pending
    (0) or ongoing (4), a rated vc ongoing (0). No duel index starts with its
    status: without statistics, SQLite would pick it for a member's duels, and
    read most of the table.

    The triggers check only what can put a member in a second one: a row that
    becomes pending or ongoing, or one whose members change while it is. So a
    file that already breaks the rule keeps working: its duels are still
    accepted, ended and cancelled, and its rated vcs rated and finished.
    """
    for statement in (
        'CREATE INDEX IF NOT EXISTS ix_duel_challenger_status'
        ' ON duel (challenger, status)',
        'CREATE INDEX IF NOT EXISTS ix_duel_challengee_status'
        ' ON duel (challengee, status)',
        # A member's challenges, newest first, without sorting them.
        'CREATE INDEX IF NOT EXISTS ix_challenge_user_id_issue_time'
        ' ON challenge (user_id, issue_time)',
        # Handles are looked up whatever their case. Not unique: a file may
        # hold a handle twice in different cases.
        'CREATE INDEX IF NOT EXISTS ix_cf_user_cache_upper_handle'
        ' ON cf_user_cache (UPPER(handle))',
        'CREATE INDEX IF NOT EXISTS ix_user_handle_guild_upper_handle'
        ' ON user_handle (guild_id, UPPER(handle))',
        # A deleted message is looked up as a repost, in every server.
        'CREATE INDEX IF NOT EXISTS ix_starboard_message_v1_starboard_msg_id'
        ' ON starboard_message_v1 (starboard_msg_id)',
        'CREATE INDEX IF NOT EXISTS ix_rated_vcs_status ON rated_vcs (status)',
        'CREATE INDEX IF NOT EXISTS ix_rated_vc_users_user_id_vc_id'
        ' ON rated_vc_users (user_id, vc_id)',
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_duel_one_active_insert
        BEFORE INSERT ON duel
        WHEN NEW.status IN (0, 4)
        BEGIN
            SELECT RAISE(ABORT, '{DUEL_BUSY}')
            WHERE EXISTS (
                SELECT 1 FROM duel
                WHERE status IN (0, 4) AND (
                    challenger IN (NEW.challenger, NEW.challengee)
                    OR challengee IN (NEW.challenger, NEW.challengee)
                )
            );
        END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_duel_one_active_update
        BEFORE UPDATE OF status, challenger, challengee ON duel
        WHEN NEW.status IN (0, 4) AND (
            OLD.status IS NULL OR OLD.status NOT IN (0, 4)
            OR NEW.challenger IS NOT OLD.challenger
            OR NEW.challengee IS NOT OLD.challengee
        )
        BEGIN
            SELECT RAISE(ABORT, '{DUEL_BUSY}')
            WHERE EXISTS (
                SELECT 1 FROM duel
                WHERE id != OLD.id AND status IN (0, 4) AND (
                    challenger IN (NEW.challenger, NEW.challengee)
                    OR challengee IN (NEW.challenger, NEW.challengee)
                )
            );
        END
        """,
        # Not for a member already in the vc: an upsert of their rating fires
        # the insert trigger too.
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_rated_vc_users_one_ongoing_insert
        BEFORE INSERT ON rated_vc_users
        WHEN EXISTS (SELECT 1 FROM rated_vcs WHERE id = NEW.vc_id AND status = 0)
            AND NOT EXISTS (
                SELECT 1 FROM rated_vc_users
                WHERE vc_id = NEW.vc_id AND user_id = NEW.user_id
            )
        BEGIN
            SELECT RAISE(ABORT, '{RATED_VC_BUSY}')
            WHERE EXISTS (
                SELECT 1 FROM rated_vc_users AS u
                JOIN rated_vcs AS v ON v.id = u.vc_id
                WHERE u.user_id = NEW.user_id AND u.vc_id != NEW.vc_id
                    AND v.status = 0
            );
        END
        """,
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_rated_vc_users_one_ongoing_update
        BEFORE UPDATE OF vc_id, user_id ON rated_vc_users
        WHEN (NEW.vc_id IS NOT OLD.vc_id OR NEW.user_id IS NOT OLD.user_id)
            AND EXISTS (
                SELECT 1 FROM rated_vcs WHERE id = NEW.vc_id AND status = 0
            )
        BEGIN
            SELECT RAISE(ABORT, '{RATED_VC_BUSY}')
            WHERE EXISTS (
                SELECT 1 FROM rated_vc_users AS u
                JOIN rated_vcs AS v ON v.id = u.vc_id
                WHERE u.user_id = NEW.user_id AND u.vc_id != NEW.vc_id
                    AND u.rowid != OLD.rowid AND v.status = 0
            );
        END
        """,
        # A finished vc made ongoing again must not put a member in two.
        f"""
        CREATE TRIGGER IF NOT EXISTS trg_rated_vcs_one_ongoing_reopen
        BEFORE UPDATE OF status ON rated_vcs
        WHEN NEW.status = 0 AND OLD.status IS NOT 0
        BEGIN
            SELECT RAISE(ABORT, '{RATED_VC_BUSY}')
            WHERE EXISTS (
                SELECT 1 FROM rated_vc_users AS mine
                JOIN rated_vc_users AS other
                    ON other.user_id = mine.user_id AND other.vc_id != mine.vc_id
                JOIN rated_vcs AS v ON v.id = other.vc_id
                WHERE mine.vc_id = NEW.id AND v.status = 0
            );
        END
        """,
    ):
        await db.execute(statement)


async def _keep_challenges_and_draw_offers(db: Database) -> None:
    """When each challenge expires, and who offered a draw, so that a restart
    loses neither.

    A pending challenge (status 0) is given the 5 minutes that challenges had
    then. The index holds pending duels only, by when they expire, for queries
    of duels whose status is 0.
    """
    for column, kind in (('expires_at', 'REAL'), ('draw_offered_by', 'INTEGER')):
        # Unless it is there already: a file's migrations can run again.
        if not await _has_column(db, 'duel', column):
            await db.execute(f'ALTER TABLE duel ADD COLUMN {column} {kind}')
    await db.execute(
        'UPDATE duel SET expires_at = issue_time + 300'
        ' WHERE status = 0 AND expires_at IS NULL'
    )
    await db.execute(
        'CREATE INDEX IF NOT EXISTS ix_duel_pending_expires_at'
        ' ON duel (expires_at) WHERE status = 0'
    )


async def _keep_the_posts_of_rated_vcs(db: Database) -> None:
    """Whether each rated vc's results were posted, and which message shows its
    standings, so that a restart loses neither.

    ``results_post`` is NULL while a rated vc runs, then 0 (not started), 1
    (started) or 2 (done). A post that starts keeps its parts, as JSON, and its
    channel, so that a retry sends the same parts to the same channel. Those
    finished before are done: they are never posted again. The index holds the
    finished ones not yet posted, for queries that say ``results_post < 2``.
    """
    columns = (
        ('results_post', 'INTEGER'),
        ('standings_message_id', 'TEXT'),
        ('results_channel_id', 'TEXT'),
        ('results_parts', 'TEXT'),
    )
    for column, kind in columns:
        # Unless it is there already: a file's migrations can run again.
        if not await _has_column(db, 'rated_vcs', column):
            await db.execute(f'ALTER TABLE rated_vcs ADD COLUMN {column} {kind}')
    await db.execute(
        'UPDATE rated_vcs SET results_post = 2'
        ' WHERE status = 1 AND results_post IS NULL'
    )
    await db.execute(
        'CREATE INDEX IF NOT EXISTS ix_rated_vcs_results_unposted'
        ' ON rated_vcs (results_post) WHERE results_post < 2'
    )


async def _remember_the_roles_the_bot_gives(db: Database) -> None:
    """The role each server chose for each purpose, such as rank Expert or
    duel pings, by ID: a role renamed stays chosen.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS bot_role (
            guild_id TEXT NOT NULL,
            role_key TEXT NOT NULL,
            role_id TEXT NOT NULL,
            PRIMARY KEY (guild_id, role_key)
        )
    """)


async def _record_the_rank_updates_of_each_server(db: Database) -> None:
    """Each server whose rank update after a contest was handled, claimed
    before it starts, so that a restart never handles it twice; and when
    this began, so that a catch-up never handles a contest rated before.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS rank_update (
            guild_id TEXT NOT NULL,
            contest_id INTEGER NOT NULL,
            claimed_at REAL NOT NULL,
            PRIMARY KEY (contest_id, guild_id)
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS rank_update_start (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            started_at REAL NOT NULL
        )
    """)
    await db.execute(
        'INSERT INTO rank_update_start (id, started_at) VALUES (1, ?)'
        ' ON CONFLICT (id) DO NOTHING',
        (time.time(),),
    )


async def _keep_the_server_and_handles_of_challenges_and_duels(
    db: Database,
) -> None:
    """The server each gitgud challenge and duel was given in, and the handles
    it is judged with, so that a member's handle in another server never
    decides it. Those given before keep NULL.
    """
    columns = (
        ('challenge', 'guild_id', 'INTEGER'),
        ('challenge', 'handle', 'TEXT'),
        ('duel', 'guild_id', 'INTEGER'),
        ('duel', 'challenger_handle', 'TEXT'),
        ('duel', 'challengee_handle', 'TEXT'),
    )
    for table, column, kind in columns:
        # Unless it is there already: a file's migrations can run again.
        if not await _has_column(db, table, column):
            await db.execute(f'ALTER TABLE {table} ADD COLUMN {column} {kind}')


async def _keep_when_members_left_rated_vcs(db: Database) -> None:
    """When a member left a rated virtual contest after its first standings,
    so that it still rates them, on what they had sent by then. Those who
    haven't left, or left before, keep NULL.
    """
    # Unless it is there already: a file's migrations can run again.
    if not await _has_column(db, 'rated_vc_users', 'left_at'):
        await db.execute('ALTER TABLE rated_vc_users ADD COLUMN left_at REAL')


async def _keep_who_referred_whom(db: Database) -> None:
    """Each time a member made another trusted with ;handle refer, in which
    server and when: so that the daily limit on referrals holds across
    restarts, and moderators can see who made a member trusted.
    """
    await db.execute("""
        CREATE TABLE IF NOT EXISTS trust_referral (
            id INTEGER PRIMARY KEY,
            guild_id TEXT NOT NULL,
            referrer_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            referred_at REAL NOT NULL
        )
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_trust_referral_referrer
        ON trust_referral (guild_id, referrer_id, referred_at)
    """)
    await db.execute("""
        CREATE INDEX IF NOT EXISTS ix_trust_referral_target
        ON trust_referral (guild_id, target_id, referred_at)
    """)


@dataclass(frozen=True)
class _Rebuild:
    """A table of migration 11, as it is made again: ``create`` names it
    ``{name}``, with its columns in the order they had.
    """

    table: str
    columns: tuple[str, ...]
    # Discord IDs that must be an integer, and those that may also be NULL.
    ids: tuple[str, ...]
    nullable_ids: tuple[str, ...]
    create: str


def _integer(column: str) -> str:
    return f"CHECK (typeof({column}) = 'integer')"


def _integer_or_null(column: str) -> str:
    return f"CHECK (typeof({column}) IN ('integer', 'null'))"


# In this order: the members of a rated vc after the vc, so that those of a vc
# left out go with it.
_REBUILDS = (
    _Rebuild(
        'user_handle',
        ('user_id', 'guild_id', 'handle', 'active'),
        ('user_id', 'guild_id'),
        (),
        f"""
        CREATE TABLE {{name}} (
            user_id     INTEGER {_integer('user_id')},
            guild_id    INTEGER {_integer('guild_id')},
            handle      TEXT,
            active      INTEGER,
            PRIMARY KEY (user_id, guild_id)
        )
        """,
    ),
    _Rebuild(
        'challenge',
        (
            'id',
            'user_id',
            'issue_time',
            'finish_time',
            'problem_name',
            'contest_id',
            'p_index',
            'rating_delta',
            'status',
            'guild_id',
            'handle',
        ),
        ('user_id',),
        ('guild_id',),
        f"""
        CREATE TABLE {{name}} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "user_id" INTEGER NOT NULL {_integer('user_id')},
            "issue_time" REAL NOT NULL,
            "finish_time" REAL,
            "problem_name" TEXT NOT NULL,
            "contest_id" INTEGER NOT NULL,
            "p_index" INTEGER NOT NULL,
            "rating_delta" INTEGER NOT NULL,
            "status" INTEGER NOT NULL,
            guild_id INTEGER {_integer_or_null('guild_id')},
            handle TEXT
        )
        """,
    ),
    _Rebuild(
        'user_challenge',
        (
            'user_id',
            'active_challenge_id',
            'issue_time',
            'score',
            'num_completed',
            'num_skipped',
        ),
        ('user_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            "user_id" INTEGER {_integer('user_id')},
            "active_challenge_id" INTEGER,
            "issue_time" REAL,
            "score" INTEGER NOT NULL,
            "num_completed" INTEGER NOT NULL,
            "num_skipped" INTEGER NOT NULL,
            PRIMARY KEY ("user_id")
        )
        """,
    ),
    _Rebuild(
        'reminder',
        ('guild_id', 'channel_id', 'role_id', 'before'),
        ('guild_id',),
        ('channel_id', 'role_id'),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')},
            channel_id INTEGER {_integer_or_null('channel_id')},
            role_id INTEGER {_integer_or_null('role_id')},
            before TEXT
        )
        """,
    ),
    _Rebuild(
        'rankup',
        ('guild_id', 'channel_id'),
        ('guild_id',),
        ('channel_id',),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')},
            channel_id INTEGER {_integer_or_null('channel_id')}
        )
        """,
    ),
    _Rebuild(
        'auto_role_update',
        ('guild_id',),
        ('guild_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')}
        )
        """,
    ),
    _Rebuild(
        'rated_vcs',
        (
            'id',
            'contest_id',
            'start_time',
            'finish_time',
            'status',
            'guild_id',
            'results_post',
            'standings_message_id',
            'results_channel_id',
            'results_parts',
        ),
        (),
        ('guild_id', 'standings_message_id', 'results_channel_id'),
        f"""
        CREATE TABLE {{name}} (
            "id" INTEGER PRIMARY KEY AUTOINCREMENT,
            "contest_id" INTEGER NOT NULL,
            "start_time" REAL,
            "finish_time" REAL,
            "status" INTEGER,
            "guild_id" INTEGER {_integer_or_null('guild_id')},
            results_post INTEGER,
            standings_message_id INTEGER {_integer_or_null('standings_message_id')},
            results_channel_id INTEGER {_integer_or_null('results_channel_id')},
            results_parts TEXT
        )
        """,
    ),
    _Rebuild(
        'rated_vc_users',
        ('vc_id', 'user_id', 'rating', 'left_at'),
        ('user_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            "vc_id" INTEGER,
            "user_id" INTEGER NOT NULL {_integer('user_id')},
            "rating" INTEGER,
            left_at REAL,

            CONSTRAINT fk_vc
            FOREIGN KEY (vc_id)
            REFERENCES rated_vcs (id),

            PRIMARY KEY (vc_id, user_id)
        )
        """,
    ),
    _Rebuild(
        'rated_vc_settings',
        ('guild_id', 'channel_id'),
        ('guild_id',),
        ('channel_id',),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')},
            channel_id INTEGER {_integer_or_null('channel_id')}
        )
        """,
    ),
    _Rebuild(
        'starboard_config_v1',
        ('guild_id', 'emoji', 'channel_id'),
        ('guild_id',),
        ('channel_id',),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER {_integer('guild_id')},
            emoji TEXT,
            channel_id INTEGER {_integer_or_null('channel_id')},
            PRIMARY KEY (guild_id, emoji)
        )
        """,
    ),
    _Rebuild(
        'starboard_emoji_v1',
        ('guild_id', 'emoji', 'threshold', 'color'),
        ('guild_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER {_integer('guild_id')},
            emoji TEXT,
            threshold INTEGER,
            color INTEGER,
            PRIMARY KEY (guild_id, emoji)
        )
        """,
    ),
    _Rebuild(
        'starboard_message_v1',
        (
            'original_msg_id',
            'starboard_msg_id',
            'guild_id',
            'emoji',
            'starboard_channel_id',
        ),
        ('original_msg_id',),
        ('starboard_msg_id', 'guild_id', 'starboard_channel_id'),
        f"""
        CREATE TABLE {{name}} (
            original_msg_id INTEGER {_integer('original_msg_id')},
            starboard_msg_id INTEGER {_integer_or_null('starboard_msg_id')},
            guild_id INTEGER {_integer_or_null('guild_id')},
            emoji TEXT,
            starboard_channel_id INTEGER {_integer_or_null('starboard_channel_id')},
            PRIMARY KEY (original_msg_id, emoji)
        )
        """,
    ),
    _Rebuild(
        'starboard_settings_v1',
        ('guild_id', 'follow_deletes'),
        ('guild_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')},
            follow_deletes INTEGER NOT NULL
        )
        """,
    ),
    _Rebuild(
        'access_settings',
        ('guild_id', 'settings'),
        ('guild_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER PRIMARY KEY {_integer('guild_id')},
            settings TEXT NOT NULL
        )
        """,
    ),
    _Rebuild(
        'bot_role',
        ('guild_id', 'role_key', 'role_id'),
        ('guild_id', 'role_id'),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER NOT NULL {_integer('guild_id')},
            role_key TEXT NOT NULL,
            role_id INTEGER NOT NULL {_integer('role_id')},
            PRIMARY KEY (guild_id, role_key)
        )
        """,
    ),
    _Rebuild(
        'rank_update',
        ('guild_id', 'contest_id', 'claimed_at'),
        ('guild_id',),
        (),
        f"""
        CREATE TABLE {{name}} (
            guild_id INTEGER NOT NULL {_integer('guild_id')},
            contest_id INTEGER NOT NULL,
            claimed_at REAL NOT NULL,
            PRIMARY KEY (contest_id, guild_id)
        )
        """,
    ),
    _Rebuild(
        'trust_referral',
        ('id', 'guild_id', 'referrer_id', 'target_id', 'referred_at'),
        ('guild_id', 'referrer_id', 'target_id'),
        (),
        f"""
        CREATE TABLE {{name}} (
            id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL {_integer('guild_id')},
            referrer_id INTEGER NOT NULL {_integer('referrer_id')},
            target_id INTEGER NOT NULL {_integer('target_id')},
            referred_at REAL NOT NULL
        )
        """,
    ),
)

_INT64 = range(-(2**63), 2**63)


def _clean_id(value: Any) -> int | None:
    """``value`` as a Discord ID, or None if it isn't one: an integer, or the
    text of one written plainly, so not ' 1', '01', '+1' or '1.0'.
    """
    if type(value) is int:
        number = value
    elif isinstance(value, str):
        try:
            number = int(value)
        except ValueError:
            return None
        if str(number) != value:
            return None
    else:
        return None
    return number if number in _INT64 else None


class UnreadableAccessSettings(Exception):
    """A server's access settings whose server can't be read: migration 11
    refuses it rather than drop that server's limits without a word.
    """


async def _store_discord_ids_as_integers(db: Database) -> None:
    """Every Discord ID as an integer, in every table: until now most were
    text, and a member's ID read back as text never equalled one from Discord.

    Each table is made again with the same columns, keys and indexes, its IDs
    INTEGER and checked to be integers. A row whose ID isn't one is logged and
    left out, with the members of a rated vc left out; a server's access
    settings stop the upgrade instead, so that no server loses its limits.

    The triggers that refuse a second ongoing rated vc name both of its
    tables, so they are dropped first and made again last, as they were.
    """
    tables = [rebuild.table for rebuild in _REBUILDS]
    marks = ', '.join('?' for _ in tables)
    triggers = await db.fetchall(
        f"SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        f' AND tbl_name IN ({marks}) ORDER BY name',
        tables,
    )
    sequences: dict[str, int] = {}
    if await _has_table(db, 'sqlite_sequence'):
        for name, seq in await db.fetchall(
            f'SELECT name, seq FROM sqlite_sequence WHERE name IN ({marks})', tables
        ):
            sequences[name] = seq
    for name, _ in triggers:
        await db.execute(f'DROP TRIGGER IF EXISTS "{name}"')

    left_out_vcs: set[int] = set()
    for rebuild in _REBUILDS:
        await _rebuild(db, rebuild, left_out_vcs)

    for _, sql in triggers:
        await db.execute(sql)
    for name, seq in sequences.items():
        highest = await db.fetchval(f'SELECT MAX(id) AS highest FROM "{name}"')
        await db.execute(
            'DELETE FROM sqlite_sequence WHERE name IN (?, ?)', (name, f'{name}_new')
        )
        await db.execute(
            'INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)',
            (name, max(seq, highest or 0)),
        )


async def _rebuild(db: Database, rebuild: _Rebuild, left_out_vcs: set[int]) -> None:
    table = rebuild.table
    new = f'{table}_new'
    indexes = await db.fetchall(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
        ' AND sql IS NOT NULL ORDER BY name',
        (table,),
    )
    rows = await db.fetchall(
        f'SELECT rowid AS rid, {", ".join(rebuild.columns)} FROM "{table}"'
    )
    kept: list[list[Any]] = []
    for rid, *values in rows:
        row = dict(zip(rebuild.columns, values, strict=True))
        problem = _unreadable_id(rebuild, row)
        if (
            problem is None
            and table == 'rated_vc_users'
            and row['vc_id'] in left_out_vcs
        ):
            problem = f'its rated vc {row["vc_id"]} was left out'
        if problem is not None:
            if table == 'access_settings':
                raise UnreadableAccessSettings(
                    f'Row {rid} of access_settings has {problem}, so its server'
                    ' is unknown. Fix that row or delete it, then start the bot'
                    ' again: this migration changed nothing.'
                )
            if table == 'rated_vcs':
                left_out_vcs.add(row['id'])
            logger.warning(
                'Migration 11 left out row %d of %s: %s', rid, table, problem
            )
            continue
        for column in rebuild.ids + rebuild.nullable_ids:
            if row[column] is not None:
                row[column] = _clean_id(row[column])
        kept.append([row[column] for column in rebuild.columns])

    await db.execute(f'DROP TABLE IF EXISTS "{new}"')
    await db.execute(rebuild.create.format(name=f'"{new}"'))
    marks = ', '.join('?' for _ in rebuild.columns)
    await db.executemany(
        f'INSERT INTO "{new}" ({", ".join(rebuild.columns)}) VALUES ({marks})',
        kept,
    )
    await db.execute(f'DROP TABLE "{table}"')
    await db.execute(f'ALTER TABLE "{new}" RENAME TO "{table}"')
    for (sql,) in indexes:
        await db.execute(sql)
    if len(kept) < len(rows):
        logger.warning(
            'Migration 11 kept %d of the %d rows of %s',
            len(kept),
            len(rows),
            table,
        )


def _unreadable_id(rebuild: _Rebuild, row: dict[str, Any]) -> str | None:
    """Why ``row`` can't keep its IDs, or None if it can."""
    for column in rebuild.ids + rebuild.nullable_ids:
        value = row[column]
        if value is None and column in rebuild.nullable_ids:
            continue
        if _clean_id(value) is None:
            return f'{column} {value!r}, which is not a Discord ID'
    return None


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, 'adopt the schema', _adopt_the_schema),
    Migration(2, 'drop the old starboard tables', _drop_the_old_starboard_tables),
    Migration(
        3,
        'index the lookups and allow one active duel or rated vc',
        _index_the_lookups,
    ),
    Migration(
        4,
        'keep the expiry of challenges and offers of draws',
        _keep_challenges_and_draw_offers,
    ),
    Migration(5, 'keep the posts of rated vcs', _keep_the_posts_of_rated_vcs),
    Migration(6, 'remember the roles the bot gives', _remember_the_roles_the_bot_gives),
    Migration(
        7,
        'record the rank updates of each server',
        _record_the_rank_updates_of_each_server,
    ),
    Migration(
        8,
        'keep the server and handles of challenges and duels',
        _keep_the_server_and_handles_of_challenges_and_duels,
    ),
    Migration(
        9,
        'keep when members left rated virtual contests',
        _keep_when_members_left_rated_vcs,
    ),
    Migration(10, 'keep who referred whom', _keep_who_referred_whom),
    Migration(11, 'store discord ids as integers', _store_discord_ids_as_integers),
)
