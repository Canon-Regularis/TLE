-- user.db as TLE made it before the custom-emoji starboards (#531, fd275d9^):
-- one starboard per server, in the tables `starboard` and `starboard_message`,
-- and no access settings. With a few rows to keep.

CREATE TABLE IF NOT EXISTS user_handle (user_id     TEXT,guild_id    TEXT,handle      TEXT,active      INTEGER,PRIMARY KEY (user_id, guild_id));
CREATE UNIQUE INDEX IF NOT EXISTS ix_user_handle_guild_handle ON user_handle (guild_id, handle);
CREATE TABLE IF NOT EXISTS cf_user_cache (handle              TEXT PRIMARY KEY,first_name          TEXT,last_name           TEXT,country             TEXT,city                TEXT,organization        TEXT,contribution        INTEGER,rating              INTEGER,maxRating           INTEGER,last_online_time    INTEGER,registration_time   INTEGER,friend_of_count     INTEGER,title_photo         TEXT);
CREATE TABLE IF NOT EXISTS duelist(
    "user_id"	INTEGER PRIMARY KEY NOT NULL,
    "rating"	INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS duel(
    "id"	INTEGER PRIMARY KEY AUTOINCREMENT,
    "challenger"	INTEGER NOT NULL,
    "challengee"	INTEGER NOT NULL,
    "issue_time"	REAL NOT NULL,
    "start_time"	REAL,
    "finish_time"	REAL,
    "problem_name"	TEXT,
    "contest_id"	INTEGER,
    "p_index"	INTEGER,
    "status"	INTEGER,
    "winner"	INTEGER,
    "type"		INTEGER
);
CREATE TABLE IF NOT EXISTS "challenge" (
    "id"	INTEGER PRIMARY KEY AUTOINCREMENT,
    "user_id"	TEXT NOT NULL,
    "issue_time"	REAL NOT NULL,
    "finish_time"	REAL,
    "problem_name"	TEXT NOT NULL,
    "contest_id"	INTEGER NOT NULL,
    "p_index"	INTEGER NOT NULL,
    "rating_delta"	INTEGER NOT NULL,
    "status"	INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS "user_challenge" (
    "user_id"	TEXT,
    "active_challenge_id"	INTEGER,
    "issue_time"	REAL,
    "score"	INTEGER NOT NULL,
    "num_completed"	INTEGER NOT NULL,
    "num_skipped"	INTEGER NOT NULL,
    PRIMARY KEY("user_id")
);
CREATE TABLE IF NOT EXISTS reminder (
    guild_id TEXT PRIMARY KEY,
    channel_id TEXT,
    role_id TEXT,
    before TEXT
);
CREATE TABLE IF NOT EXISTS starboard (guild_id     TEXT PRIMARY KEY,channel_id   TEXT);
CREATE TABLE IF NOT EXISTS starboard_message (original_msg_id    TEXT PRIMARY KEY,starboard_msg_id   TEXT,guild_id           TEXT);
CREATE TABLE IF NOT EXISTS rankup (guild_id     TEXT PRIMARY KEY,channel_id   TEXT);
CREATE TABLE IF NOT EXISTS auto_role_update (guild_id     TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS "rated_vcs" (
    "id"	         INTEGER PRIMARY KEY AUTOINCREMENT,
    "contest_id"     INTEGER NOT NULL,
    "start_time"     REAL,
    "finish_time"    REAL,
    "status"         INTEGER,
    "guild_id"       TEXT
);
CREATE TABLE IF NOT EXISTS "rated_vc_users" (
    "vc_id"	         INTEGER,
    "user_id"        TEXT NOT NULL,
    "rating"         INTEGER,

    CONSTRAINT fk_vc
        FOREIGN KEY (vc_id)
        REFERENCES rated_vcs(id),

    PRIMARY KEY(vc_id, user_id)
);
CREATE TABLE IF NOT EXISTS rated_vc_settings (
    guild_id TEXT PRIMARY KEY,
    channel_id TEXT
);

INSERT INTO user_handle VALUES ('1', '100', 'tourist', 1);
INSERT INTO duelist VALUES (1, 1600);
INSERT INTO starboard VALUES ('100', '200');
INSERT INTO starboard_message VALUES ('11', '12', '100');
