"""
Startup schema upgrade. Base.metadata.create_all() only creates MISSING TABLES; it never adds a
column to a table that already exists, so a database created by an older version would fail on
the new columns. This adds them (works on SQLite and Postgres), backfills existing rows, and
creates the unique indexes. Safe to run on every start: every step checks first.
"""
import logging
from sqlalchemy import inspect, text

from db import models

log = logging.getLogger(__name__)

# (table, column, DDL type/default). Portable: both SQLite (>=3.23) and Postgres accept this.
_NEW_COLUMNS = [
    ("student_attempts", "grade_count", "INTEGER NOT NULL DEFAULT 0"),
    ("exams", "practice_mode", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("exams", "share_code", "VARCHAR"),
]
_NEW_INDEXES = [
    ("uq_student_answers_attempt_question", "CREATE UNIQUE INDEX IF NOT EXISTS uq_student_answers_attempt_question ON student_answers (attempt_id, question_id)"),
    ("ix_exams_share_code", "CREATE UNIQUE INDEX IF NOT EXISTS ix_exams_share_code ON exams (share_code)"),
]


def upgrade_schema(engine):
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column, ddl in _NEW_COLUMNS:
            if table in insp.get_table_names() and column not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
                log.warning("Schema upgrade: added %s.%s", table, column)

        # Every existing exam gets its own share code.
        rows = conn.execute(text("SELECT id FROM exams WHERE share_code IS NULL")).fetchall()
        for (exam_id,) in rows:
            conn.execute(text("UPDATE exams SET share_code = :c WHERE id = :i"),
                         {"c": models.new_share_code(), "i": exam_id})
        if rows:
            log.warning("Schema upgrade: generated share codes for %d existing exams", len(rows))

    for name, ddl in _NEW_INDEXES:
        try:
            with engine.begin() as conn:
                conn.execute(text(ddl))
        except Exception as e:  # e.g. duplicate rows already exist; the app still works without the index
            log.warning("Schema upgrade: could not create %s (%s). See db/migrations/006 for the duplicate check.", name, e)
