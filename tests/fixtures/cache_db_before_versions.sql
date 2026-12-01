-- cache.db as TLE made it just before versions (create_tables at e8a1786),
-- dumped by sqlite3, with a row to keep.

CREATE TABLE contest (id             INTEGER NOT NULL,name           TEXT,start_time     INTEGER,duration       INTEGER,type           TEXT,phase          TEXT,prepared_by    TEXT,PRIMARY KEY (id));
INSERT INTO "contest" VALUES(1,'Round #1',1000,7200,'CF','FINISHED',NULL);
CREATE TABLE problem (contest_id       INTEGER,problemset_name  TEXT,[index]          TEXT,name             TEXT NOT NULL,type             TEXT,points           REAL,rating           INTEGER,tags             TEXT,PRIMARY KEY (name));
CREATE TABLE problem2 (
                    contest_id       INTEGER,
                    problemset_name  TEXT,
                    [index]          TEXT,
                    name             TEXT NOT NULL,
                    type             TEXT,
                    points           REAL,
                    rating           INTEGER,
                    tags             TEXT,
                    PRIMARY KEY (contest_id, [index])
                );
CREATE TABLE rating_change (contest_id           INTEGER NOT NULL,handle               TEXT NOT NULL,rank                 INTEGER,rating_update_time   INTEGER,old_rating           INTEGER,new_rating           INTEGER,UNIQUE (contest_id, handle));
CREATE INDEX ix_rating_change_contest_id
                ON rating_change (contest_id)
            ;
CREATE INDEX ix_rating_change_handle
                ON rating_change (handle)
            ;
CREATE INDEX ix_rating_change_handle_time_rating
                ON rating_change (handle, rating_update_time, new_rating)
            ;
CREATE INDEX ix_problem2_contest_id
                ON problem2 (contest_id)
            ;
