-- Migration 007: per-exam share code + practice mode.
-- NOTE: the app applies this automatically at startup (db/schema_upgrade.py), on SQLite and Postgres,
-- including the share-code backfill for existing exams. This file is the manual equivalent.
--   practice_mode  — owner switch; default off = one attempt per student per exam (existing rows stay off)
--   share_code     — random code students need to start an attempt (existing rows are backfilled by the app)

ALTER TABLE exams ADD COLUMN practice_mode BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE exams ADD COLUMN share_code VARCHAR;

CREATE UNIQUE INDEX IF NOT EXISTS ix_exams_share_code ON exams(share_code);
