-- Migration 006: duplicate-submit / re-grade protection.
--  * student_attempts.grade_count  — AI grading runs so far (initial + owner re-grades, capped in code)
--  * one answer per (attempt, question) — database backstop for double submits
--
-- The unique index fails if duplicate rows already exist. Check first (works on SQLite and Postgres):
--   SELECT attempt_id, question_id, COUNT(*) FROM student_answers GROUP BY 1,2 HAVING COUNT(*) > 1;
-- and delete the extra rows (keep the lowest id) before applying.
--
-- On Postgres the SQLite-only run_migrations.py can't be used; run this file with psql instead.
-- (Postgres: DEFAULT 0 NOT NULL is fine as written; SQLite accepts it too.)

ALTER TABLE student_attempts ADD COLUMN grade_count INTEGER NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS uq_student_answers_attempt_question ON student_answers(attempt_id, question_id);
