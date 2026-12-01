"""The schema of user.db, one numbered migration at a time.

Run by ``tle.kcpc.core.migrations``: each migration in one transaction, with
the version it brings the file to. Never edit a released migration: change the
schema by adding a new one.
"""

from tle import constants
from tle.kcpc.core.db import Database
from tle.kcpc.core.migrations.base import Migration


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
    # TODO: Make duel tables guild-aware.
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


async def _drop_the_old_starboard_tables(db: Database) -> None:
    """Migration 1 copied them into the _v1 tables; kept, they came back
    whenever a server's last starboard was deleted.
    """
    await db.execute('DROP TABLE IF EXISTS starboard')
    await db.execute('DROP TABLE IF EXISTS starboard_message')


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, 'adopt the schema', _adopt_the_schema),
    Migration(2, 'drop the old starboard tables', _drop_the_old_starboard_tables),
)
