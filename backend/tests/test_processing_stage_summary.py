# SPDX-License-Identifier: GPL-3.0-only
"""Regression coverage for processing dashboard queries on additive/legacy SQLite schemas."""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import routes
from app.db.database import Base
from app.db.models import Catalog, Job, MediaFile, ProcessingStageRecord

from app.db.processing_stage_migrations import ensure_processing_stage_file_ids
from app.services.processing_stage_summary import processing_stage_rows_query
from app.services.analytics import file_size_bucket, media_duration_bucket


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



class ProcessingJobCounterNormalizationTests(unittest.TestCase):
    def test_failed_jobs_are_counted_as_errors_and_retry_wait_as_queued(self):
        counts = routes._normalize_job_status_counts({
            "queued": 4,
            "retry_wait": 2,
            "processing": 1,
            "completed": 7,
            "error": 1,
            "failed": 3,
            "cancelled": 2,
        })
        self.assertEqual(counts, {
            "queued": 6,
            "processing": 1,
            "completed": 7,
            "error": 4,
            "cancelled": 2,
        })

    def test_missing_status_buckets_are_zero(self):
        self.assertEqual(
            routes._normalize_job_status_counts({"queued": 1}),
            {"queued": 1, "processing": 0, "completed": 0, "error": 0, "cancelled": 0},
        )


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


class ProcessingStageSummaryEndpointTests(unittest.TestCase):
    def test_complete_endpoint_returns_all_nine_stages_and_eta(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            now = datetime.utcnow()
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/TEST", name="TEST", enabled=True)
                db.add(catalog)
                db.flush()
                media = MediaFile(
                    path="C:/TEST/photo.mp4",
                    name="photo.mp4",
                    extension=".mp4",
                    media_type="video",
                    size=2 * 1024 * 1024,
                    duration=12.5,
                    status="processing",
                    stage="metadata",
                    is_missing=False,
                    is_hidden=False,
                )
                db.add(media)
                db.flush()
                # SQLite's numeric affinity can contain TEXT when updated outside
                # SQLAlchemy (for example after a partial import or manual repair).
                db.execute(
                    text("UPDATE media_files SET size=:size, duration=:duration WHERE id=:id"),
                    {"size": "invalid-size", "duration": "invalid-duration", "id": media.id},
                )
                db.expire(media, ["size", "duration"])
                job = Job(
                    file_id=media.id,
                    status="processing",
                    stage="metadata",
                    error="",
                )
                db.add(job)
                db.flush()
                db.add(ProcessingStageRecord(
                    job_id=job.id,
                    file_id=media.id,
                    stage_index=1,
                    stage_key="metadata",
                    status="completed",
                    message="",
                    started_at=now - timedelta(seconds=2),
                    completed_at=now,
                    updated_at=now,
                ))
                db.commit()

                with (
                    patch.object(routes.settings, "enable_face_detection", False),
                    patch.object(routes.settings, "auto_create_groups", False),
                    patch.object(
                        routes,
                        "analytics_summary",
                        return_value={
                            "enabled": False,
                            "collect_performance": False,
                            "buckets": [],
                        },
                    ),
                    patch.object(
                        routes.face_worker,
                        "status",
                        return_value={
                            "current": {},
                            "models": {"ready": False, "download": {}},
                            "last_error": "",
                            "running": False,
                        },
                    ),
                    patch.object(routes.processor, "current", {}),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            self.assertEqual(result["total_files"], 1)
            self.assertEqual(len(result["stages"]), 9)
            self.assertEqual(result["stages"][0]["completed"], 1)
            self.assertEqual(result["stages"][0]["progress"], 100)
            self.assertEqual(result["stages"][1]["queued"], 0)
            self.assertEqual(result["stages"][1]["waiting_previous_stage_count"], 1)
            self.assertEqual(result["stages"][1]["state"], "waiting_previous_stage")
            self.assertEqual(result["stages"][7]["state"], "skipped")
            self.assertEqual(result["stages"][8]["index"], 9)
            self.assertEqual(result["stages"][8]["state"], "skipped")
            self.assertTrue(result["eta"]["enabled"])
            self.assertIsNotNone(result["eta"]["catalog_seconds"])
            self.assertNotIn("summary_degraded", result)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()


    def test_face_and_album_stages_wait_for_their_predecessors(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/WAITING", name="WAITING", enabled=True)
                db.add(catalog)
                db.flush()
                for index in range(2):
                    media = MediaFile(
                        path=f"C:/WAITING/{index}.jpg",
                        name=f"{index}.jpg",
                        extension=".jpg",
                        media_type="image",
                        size=1024 * 1024,
                        duration=0,
                        status="queued",
                        stage="queued",
                        is_missing=False,
                        is_hidden=False,
                    )
                    db.add(media)
                    db.flush()
                    db.add(Job(file_id=media.id, status="queued", stage="queued", error=""))
                db.commit()

                with (
                    patch.object(routes.settings, "enable_face_detection", True),
                    patch.object(routes.settings, "auto_create_groups", True),
                    patch.object(routes, "analytics_summary", return_value={"enabled": False, "buckets": []}),
                    patch.object(routes, "estimate_operation_seconds", return_value={"average_seconds": 10.0, "sample_count": 1}),
                    patch.object(routes, "estimate_image_ocr_stage_seconds", return_value={"average_seconds": 10.0, "sample_count": 1}),
                    patch.object(
                        routes.face_worker,
                        "status",
                        return_value={"current": {}, "models": {}, "last_error": "", "running": False},
                    ),
                    patch.object(routes.processor, "current", {}),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            stage8 = next(item for item in result["stages"] if item["index"] == 8)
            stage9 = next(item for item in result["stages"] if item["index"] == 9)
            self.assertEqual(stage8["state"], "waiting_previous_stage")
            self.assertEqual(stage8["progress"], 0)
            self.assertEqual(stage8["waiting_previous_stage_count"], 2)
            self.assertEqual(stage8["remaining"], 2)
            self.assertEqual(stage9["state"], "waiting_previous_stage")
            self.assertEqual(stage9["progress"], 0)
            self.assertEqual(stage9["waiting_for_stage"], 8)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()

    def test_catalog_eta_sums_sequential_stages_one_to_seven_face_worker_and_album_builder(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/ETA", name="ETA", enabled=True)
                db.add(catalog)
                db.flush()
                for index in range(15):
                    media = MediaFile(
                        path=f"C:/ETA/{index:02}.jpg",
                        name=f"{index:02}.jpg",
                        extension=".jpg",
                        media_type="image",
                        size=2 * 1024 * 1024,
                        duration=0,
                        status="queued",
                        stage="queued",
                        is_missing=False,
                        is_hidden=False,
                    )
                    db.add(media)
                    db.flush()
                    db.add(Job(file_id=media.id, status="queued", stage="queued", error=""))
                db.commit()

                def estimate(_buckets, operation, _media_type, _size, _duration=None):
                    average = (
                        120.0 if operation == "stage_9" else
                        5.0 if operation in {"face_detection", "face_vectorization"} else
                        10.0
                    )
                    return {
                        "average_seconds": average,
                        "sample_count": 1,
                        "precision": "exact",
                    }

                with (
                    patch.object(routes.settings, "enable_face_detection", True),
                    patch.object(routes.settings, "auto_create_groups", True),
                    patch.object(
                        routes,
                        "analytics_summary",
                        return_value={"enabled": True, "collect_performance": True, "buckets": []},
                    ),
                    patch.object(routes, "estimate_operation_seconds", side_effect=estimate),
                    patch.object(
                        routes,
                        "estimate_image_ocr_stage_seconds",
                        return_value={"average_seconds": 10.0, "sample_count": 1, "precision": "exact"},
                    ),
                    patch.object(
                        routes.face_worker,
                        "status",
                        return_value={"current": {}, "models": {}, "last_error": "", "running": False},
                    ),
                    patch.object(routes.processor, "current", {}),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            eta = result["eta"]
            self.assertEqual(eta["core_pipeline_seconds"], 15 * 7 * 10)
            self.assertEqual(eta["face_worker_seconds"], 15 * 10)
            self.assertEqual(eta["album_builder_seconds"], 120)
            self.assertEqual(
                eta["catalog_seconds"],
                eta["core_pipeline_seconds"] + eta["face_worker_seconds"] + eta["album_builder_seconds"],
            )
            self.assertGreater(eta["catalog_seconds"], max(eta["core_pipeline_seconds"], eta["face_worker_seconds"]))
            self.assertEqual(
                eta["model"],
                "sequential(stage_1_to_7 + stage_8_face_worker + stage_9_album_builder)",
            )
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()

    def test_stage_eta_is_unavailable_when_remaining_files_are_blocked_by_errors(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            now = datetime.utcnow()
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/BLOCKED", name="BLOCKED", enabled=True)
                db.add(catalog)
                db.flush()
                for index in range(2):
                    media = MediaFile(
                        path=f"C:/BLOCKED/{index}.jpg",
                        name=f"{index}.jpg",
                        extension=".jpg",
                        media_type="image",
                        size=1024 * 1024,
                        duration=0,
                        status="processing",
                        stage="visual_analysis",
                        is_missing=False,
                        is_hidden=False,
                    )
                    db.add(media)
                    db.flush()
                    job = Job(file_id=media.id, status="processing", stage="visual_analysis", error="")
                    db.add(job)
                    db.flush()
                    db.add(ProcessingStageRecord(
                        job_id=job.id,
                        file_id=media.id,
                        stage_index=4,
                        stage_key="visual_analysis",
                        status="processing" if index == 0 else "failed",
                        message="" if index == 0 else "Vision failed",
                        started_at=now - timedelta(seconds=2),
                        completed_at=None if index == 0 else now,
                        updated_at=now,
                    ))
                db.commit()

                def estimate(*_args, **_kwargs):
                    return {"average_seconds": 10.0, "sample_count": 1, "precision": "exact"}

                with (
                    patch.object(routes.settings, "enable_face_detection", False),
                    patch.object(routes.settings, "auto_create_groups", False),
                    patch.object(routes, "analytics_summary", return_value={"enabled": True, "buckets": []}),
                    patch.object(routes, "estimate_operation_seconds", side_effect=estimate),
                    patch.object(routes.face_worker, "status", return_value={"current": {}, "running": False}),
                    patch.object(routes.processor, "current", {}),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            stage4 = next(item for item in result["stages"] if item["index"] == 4)
            self.assertEqual(stage4["remaining"], 2)
            self.assertEqual(stage4["eta_estimated_files"], 1)
            self.assertEqual(stage4["eta_blocked_files"], 1)
            self.assertFalse(stage4["eta_complete"])
            self.assertIsNone(stage4["eta_seconds"])
            self.assertLess(stage4["eta_coverage_percent"], 100)
            stage5 = next(item for item in result["stages"] if item["index"] == 5)
            self.assertEqual(stage5["state"], "waiting_previous_stage")
            self.assertEqual(stage5["progress"], 0)
            self.assertEqual(stage5["queued"], 0)
            self.assertEqual(stage5["waiting_previous_stage_count"], 2)
            self.assertEqual(stage5["remaining"], 2)
            self.assertEqual(stage5["processing"], 0)
            self.assertEqual(stage5["errors"], 0)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()

    def test_elapsed_time_overrun_reduces_live_stage_eta_and_is_reported(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            now = datetime.utcnow()
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/OVERRUN", name="OVERRUN", enabled=True)
                db.add(catalog)
                db.flush()
                media = MediaFile(
                    path="C:/OVERRUN/current.jpg",
                    name="current.jpg",
                    extension=".jpg",
                    media_type="image",
                    size=1024 * 1024,
                    duration=0,
                    status="processing",
                    stage="visual_analysis",
                    is_missing=False,
                    is_hidden=False,
                )
                db.add(media)
                db.flush()
                job = Job(file_id=media.id, status="processing", stage="visual_analysis", error="")
                db.add(job)
                db.flush()
                for stage_index in range(1, 4):
                    stage_started = now - timedelta(seconds=50 - (stage_index - 1) * 10)
                    db.add(ProcessingStageRecord(
                        job_id=job.id,
                        file_id=media.id,
                        stage_index=stage_index,
                        stage_key=f"completed_{stage_index}",
                        status="completed",
                        started_at=stage_started,
                        completed_at=stage_started + timedelta(seconds=10),
                        updated_at=stage_started + timedelta(seconds=10),
                    ))
                db.add(ProcessingStageRecord(
                    job_id=job.id,
                    file_id=media.id,
                    stage_index=4,
                    stage_key="visual_analysis",
                    status="processing",
                    started_at=now - timedelta(seconds=20),
                    updated_at=now,
                ))
                db.commit()

                def estimate(_buckets, operation, *_args):
                    return {
                        "average_seconds": 10.0,
                        "sample_count": 1,
                        "precision": "exact",
                    }

                current = {
                    "job_id": job.id,
                    "file_id": media.id,
                    "stage_index": 4,
                    "stage": "visual_analysis",
                    "stage_started_at": (now - timedelta(seconds=20)).timestamp(),
                    "file_started_at": (now - timedelta(seconds=100)).timestamp(),
                    "catalog_id": catalog.id,
                }
                with (
                    patch.object(routes.settings, "enable_face_detection", False),
                    patch.object(routes.settings, "auto_create_groups", False),
                    patch.object(routes, "analytics_summary", return_value={"enabled": True, "buckets": []}),
                    patch.object(routes, "estimate_operation_seconds", side_effect=estimate),
                    patch.object(routes.face_worker, "status", return_value={"current": {}, "running": False}),
                    patch.object(routes.processor, "current", current),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            stage4 = next(item for item in result["stages"] if item["index"] == 4)
            self.assertTrue(stage4["eta_overrun"])
            self.assertFalse(stage4["eta_complete"])
            self.assertIsNone(stage4["eta_seconds"])
            self.assertTrue(result["eta"]["current_file_overrun"])
            self.assertFalse(result["eta"]["current_file_complete"])
            self.assertIsNone(result["eta"]["current_file_seconds"])
            self.assertEqual(result["eta"]["current_stage_elapsed_seconds"], 20.0)
            self.assertEqual(result["eta"]["current_file_elapsed_seconds"], 50.0)
            self.assertEqual(
                [item["stage_index"] for item in result["eta"]["current_file_stage_breakdown"]],
                [4, 5, 6, 7],
            )
            self.assertIsNone(result["eta"]["current_file_stage_breakdown"][0]["remaining_seconds"])
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()


class ProcessingAnalyticsBucketInputTests(unittest.TestCase):
    def test_invalid_or_non_finite_file_size_uses_smallest_bucket(self):
        for value in ("not-a-size", float("nan"), float("inf"), None):
            with self.subTest(value=value):
                self.assertEqual(file_size_bucket(value), "0–10 KB")

    def test_invalid_or_non_finite_duration_uses_zero_duration_bucket(self):
        for value in ("not-a-duration", float("nan"), float("inf"), None):
            with self.subTest(value=value):
                self.assertEqual(media_duration_bucket(value), "0–30 с")


class ProcessingStageSummaryFallbackTests(unittest.TestCase):
    def test_unexpected_eta_failure_returns_real_queue_counters_instead_of_500(self):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(engine)
        try:
            with Session(engine, expire_on_commit=False) as db:
                catalog = Catalog(path="C:/TEST", name="TEST")
                db.add(catalog)
                db.flush()
                media = MediaFile(
                    path="C:/TEST/queued.jpg", name="queued.jpg", extension=".jpg",
                    media_type="image", size=1024, duration=0,
                    status="queued", stage="queued", is_missing=False, is_hidden=False,
                )
                db.add(media)
                db.flush()
                db.add(Job(file_id=media.id, status="queued", stage="queued", error=""))
                db.commit()

                with (
                    patch.object(routes.face_worker, "status", return_value={"current": {}, "running": False}),
                    patch.object(
                        routes,
                        "_processing_stage_summary_impl",
                        side_effect=ValueError("simulated corrupted ETA sample"),
                    ),
                ):
                    result = routes.processing_stage_summary(
                        catalog_id=catalog.id,
                        actor=SimpleNamespace(role="owner"),
                        db=db,
                    )

            self.assertTrue(result["summary_degraded"])
            self.assertEqual(result["total_files"], 1)
            self.assertEqual(len(result["stages"]), 9)
            self.assertEqual(result["stages"][0]["queued"], 1)
        finally:
            Base.metadata.drop_all(engine)
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
