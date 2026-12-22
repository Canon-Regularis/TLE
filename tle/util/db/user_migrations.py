"""The schema of user.db, one numbered migration at a time.

Run by ``tle.kcpc.core.migrations``: each migration in one transaction, with
the version it brings the file to. Never edit a released migration: change the
schema by adding a new one.
"""

import time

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
    # The server of each duel, and its handles: migration 8.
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
)
