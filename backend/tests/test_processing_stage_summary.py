# SPDX-License-Identifier: GPL-3.0-only
"""Regression coverage for processing dashboard queries on additive/legacy SQLite schemas."""
import unittest

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.db.models import Job, MediaFile
from app.db.processing_stage_migrations import ensure_processing_stage_file_ids
from app.services.processing_stage_summary import processing_stage_rows_query


def _legacy_stage_summary_database():
    engine = create_engine("sqlite:///:memory:", future=True)
    with engine.begin() as connection:
        # Deliberately omit newer optional MediaFile/Job columns. The queue page
        # can still read these core columns, so the stage-summary projection must
        # not require the entire latest ORM model to be present.
        connection.execute(text("""
            CREATE TABLE media_files (
                id INTEGER PRIMARY KEY,
                path VARCHAR(4096) NOT NULL,
                name VARCHAR(512) NOT NULL,
                media_type VARCHAR(20) NOT NULL,
                size INTEGER DEFAULT 0,
                duration FLOAT DEFAULT 0,
                is_missing BOOLEAN DEFAULT 0,
                is_hidden BOOLEAN DEFAULT 0,
                stage VARCHAR(50) DEFAULT 'queued'
            )
        """))
        connection.execute(text("""
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY,
                file_id INTEGER NOT NULL,
                status VARCHAR(30) DEFAULT 'queued',
                stage VARCHAR(50) DEFAULT 'queued',
                error TEXT DEFAULT ''
            )
        """))
        connection.execute(text("""
            INSERT INTO media_files
                (id, path, name, media_type, size, duration, is_missing, is_hidden, stage)
            VALUES
                (1, 'C:/TEST/one.mp4', 'one.mp4', 'video', 1048576, 12.5, 0, 0, 'visual_analysis'),
                (2, 'C:/TEST/two.jpg', 'two.jpg', 'image', 524288, 0, 0, 0, 'queued')
        """))
        connection.execute(text("""
            INSERT INTO jobs (id, file_id, status, stage, error)
            VALUES
                (11, 1, 'processing', 'visual_analysis', ''),
                (12, 2, 'queued', 'queued', '')
        """))
    return engine


class ProcessingStageSummaryLegacyDatabaseTests(unittest.TestCase):
    def _latest_jobs(self):
        return (
            select(func.max(Job.id).label("job_id"), Job.file_id.label("file_id"))
            .group_by(Job.file_id)
            .subquery()
        )

    def test_summary_reads_core_columns_without_all_optional_model_columns(self):
        engine = _legacy_stage_summary_database()
        try:
            with Session(engine) as db:
                rows = db.execute(processing_stage_rows_query(self._latest_jobs())).all()

            self.assertEqual(len(rows), 2)
            by_name = {media.name: job for media, job in rows}
            self.assertEqual(by_name["one.mp4"].status, "processing")
            self.assertEqual(by_name["one.mp4"].stage, "visual_analysis")
            self.assertEqual(by_name["two.jpg"].status, "queued")
        finally:
            engine.dispose()

    def test_summary_projection_keeps_catalog_scope_filter(self):
        engine = _legacy_stage_summary_database()
        try:
            scope = MediaFile.path.startswith("C:/TEST/one", autoescape=True)
            with Session(engine) as db:
                rows = db.execute(processing_stage_rows_query(self._latest_jobs(), scope)).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0].name, "one.mp4")
        finally:
            engine.dispose()

    def test_legacy_stage_journal_file_ids_are_added_and_backfilled_from_jobs(self):
        engine = create_engine("sqlite:///:memory:", future=True)
        try:
            with engine.begin() as connection:
                connection.execute(text("""
                    CREATE TABLE jobs (
                        id INTEGER PRIMARY KEY,
                        file_id INTEGER NOT NULL
                    )
                """))
                connection.execute(text("""
                    CREATE TABLE processing_stage_records (
                        id INTEGER PRIMARY KEY,
                        job_id INTEGER NOT NULL,
                        stage_index INTEGER NOT NULL,
                        status VARCHAR(24) DEFAULT 'pending',
                        message TEXT DEFAULT ''
                    )
                """))
                connection.execute(text("INSERT INTO jobs (id, file_id) VALUES (21, 101), (22, 202)"))
                connection.execute(text("""
                    INSERT INTO processing_stage_records (id, job_id, stage_index, status, message)
                    VALUES (1, 21, 1, 'completed', 'metadata saved'),
                           (2, 22, 4, 'failed', 'vision failed')
                """))
                changed = ensure_processing_stage_file_ids(connection)
                rows = connection.execute(text(
                    "SELECT job_id, file_id, stage_index, status, message "
                    "FROM processing_stage_records ORDER BY id"
                )).all()

            self.assertEqual(changed, 2)
            self.assertEqual(rows, [
                (21, 101, 1, "completed", "metadata saved"),
                (22, 202, 4, "failed", "vision failed"),
            ])
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
