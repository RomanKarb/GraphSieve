# SPDX-License-Identifier: GPL-3.0-only
"""Additive migrations for durable per-file processing stage history."""
from sqlalchemy import inspect, text


def ensure_processing_stage_file_ids(connection) -> int:
    """Add and backfill processing_stage_records.file_id without losing history.

    Early stage-journal tables were created before file_id was added to the ORM.
    SQLite CREATE TABLE IF NOT EXISTS does not add that later column to an
    existing table, so upgrades must handle it explicitly.
    """
    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    if "processing_stage_records" not in tables or "jobs" not in tables:
        return 0

    columns = {column["name"] for column in inspector.get_columns("processing_stage_records")}
    if "file_id" not in columns:
        connection.execute(text(
            "ALTER TABLE processing_stage_records ADD COLUMN file_id INTEGER"
        ))

    result = connection.execute(text(
        "UPDATE processing_stage_records "
        "SET file_id=(SELECT jobs.file_id FROM jobs "
        "WHERE jobs.id=processing_stage_records.job_id) "
        "WHERE file_id IS NULL"
    ))
    return max(0, int(result.rowcount or 0))
