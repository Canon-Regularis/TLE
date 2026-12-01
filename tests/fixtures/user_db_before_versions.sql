-- user.db as TLE made it just before versions (create_tables at e8a1786),
-- dumped by sqlite3, with a few rows to keep.

CREATE TABLE access_settings (
                guild_id TEXT PRIMARY KEY,
                settings TEXT NOT NULL
            );
INSERT INTO "access_settings" VALUES('100','{}');
CREATE TABLE auto_role_update (
                guild_id TEXT PRIMARY KEY
            );
CREATE TABLE cf_user_cache (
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
            );
CREATE TABLE "challenge" (
                "id" INTEGER PRIMARY KEY AUTOINCREMENT,
                "user_id" TEXT NOT NULL,
                "issue_time" REAL NOT NULL,
                "finish_time" REAL,
                "problem_name" TEXT NOT NULL,
                "contest_id" INTEGER NOT NULL,
                "p_index" INTEGER NOT NULL,
                "rating_delta" INTEGER NOT NULL,
                "status" INTEGER NOT NULL
            );
CREATE TABLE duel(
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
            );
CREATE TABLE duelist(
                "user_id"  INTEGER PRIMARY KEY NOT NULL,
                "rating"   INTEGER NOT NULL
            );
INSERT INTO "duelist" VALUES(1,1500);
CREATE TABLE rankup (
                guild_id TEXT PRIMARY KEY,
                channel_id TEXT
            );
CREATE TABLE rated_vc_settings (
                guild_id TEXT PRIMARY KEY,
                channel_id TEXT
            );
CREATE TABLE "rated_vc_users" (
                "vc_id" INTEGER,
                "user_id" TEXT NOT NULL,
                "rating" INTEGER,

                CONSTRAINT fk_vc
                FOREIGN KEY (vc_id)
                REFERENCES rated_vcs (id),

                PRIMARY KEY (vc_id, user_id)
            );
CREATE TABLE "rated_vcs" (
                "id" INTEGER PRIMARY KEY AUTOINCREMENT,
                "contest_id" INTEGER NOT NULL,
                "start_time" REAL,
                "finish_time" REAL,
                "status" INTEGER,
                "guild_id" TEXT
            );
CREATE TABLE "reminder" (
                guild_id TEXT PRIMARY KEY,
                channel_id TEXT,
                role_id TEXT,
                before TEXT
            );
CREATE TABLE starboard_config_v1 (
                guild_id TEXT,
                emoji TEXT,
                channel_id TEXT,
                PRIMARY KEY (guild_id, emoji)
            );
INSERT INTO "starboard_config_v1" VALUES('100','star','200');
CREATE TABLE starboard_emoji_v1 (
                guild_id TEXT,
                emoji TEXT,
                threshold INTEGER,
                color INTEGER,
                PRIMARY KEY (guild_id, emoji)
            );
INSERT INTO "starboard_emoji_v1" VALUES('100','star',3,1193046);
CREATE TABLE starboard_message_v1 (
                original_msg_id TEXT,
                starboard_msg_id TEXT,
                guild_id TEXT,
                emoji TEXT, starboard_channel_id TEXT,
                PRIMARY KEY (original_msg_id, emoji)
            );
INSERT INTO "starboard_message_v1" VALUES('11','12','100','star','200');
CREATE TABLE starboard_settings_v1 (
                guild_id TEXT PRIMARY KEY,
                follow_deletes INTEGER NOT NULL
            );
CREATE TABLE "user_challenge" (
                "user_id" TEXT,
                "active_challenge_id" INTEGER,
                "issue_time" REAL,
                "score" INTEGER NOT NULL,
                "num_completed" INTEGER NOT NULL,
                "num_skipped" INTEGER NOT NULL,
                PRIMARY KEY ("user_id")
            );
CREATE TABLE user_handle (
                user_id     TEXT,
                guild_id    TEXT,
                handle      TEXT,
                active      INTEGER,
                PRIMARY KEY (user_id, guild_id)
            );
INSERT INTO "user_handle" VALUES('1','100','tourist',1);
CREATE UNIQUE INDEX ix_user_handle_guild_handle ON user_handle (guild_id, handle)
        ;
