# SPDX-License-Identifier: GPL-3.0-only
"""Bounded background regeneration of gallery thumbnails and OCR evidence."""
from __future__ import annotations

import gc
import threading
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from app.db.database import SessionLocal
from app.db.models import MediaFile, MediaOCRBlock
from app.services.analysis import extract_ocr_blocks_detailed, normalize_ocr_text
from app.services.media_preview import create_media_thumbnail, create_video_thumbnail, should_collect_image_garbage
from app.core.config import settings, resolve_data_path


class PreviewOCRRebuildWorker:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._empty_state()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "running": False, "processed": 0, "total": 0,
            "thumbnail_errors": 0, "ocr_errors": 0, "ocr_skipped": 0, "last_error": "",
            "current": "", "started_at": None, "finished_at": None,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return {**self._state, "already_running": True}
            self._state = self._empty_state()
            self._state["running"] = True
            from datetime import datetime
            self._state["started_at"] = datetime.utcnow().isoformat()
            self._thread = threading.Thread(
                target=self._run, name="GraphSieve-PreviewOCR-Rebuild", daemon=True,
            )
            self._thread.start()
            return dict(self._state)

    def _increment(self, **values: Any) -> None:
        with self._lock:
            for key, value in values.items():
                if key in {"processed", "thumbnail_errors", "ocr_errors", "ocr_skipped"}:
                    self._state[key] += int(value)
                else:
                    self._state[key] = value

    def _run(self) -> None:
        last_id = 0
        processed_since_gc = 0
        try:
            with SessionLocal() as db:
                self._state["total"] = int(db.scalar(
                    select(func.count(MediaFile.id)).where(
                        MediaFile.media_type.in_(("image", "video")),
                        MediaFile.is_missing.is_(False),
                    )
                ) or 0)
            thumb_dir = (resolve_data_path(settings.data_dir) / "thumbnails").resolve()
            while True:
                # Keyset pagination keeps resident query results bounded for 100k+ files.
                with SessionLocal() as db:
                    ids = db.scalars(
                        select(MediaFile.id).where(
                            MediaFile.media_type.in_(("image", "video")),
                            MediaFile.is_missing.is_(False),
                            MediaFile.id > last_id,
                        ).order_by(MediaFile.id).limit(24)
                    ).all()
                if not ids:
                    break
                for file_id in ids:
                    last_id = int(file_id)
                    old_thumbnail = ""
                    source_path = ""
                    media_type = "image"
                    with SessionLocal() as db:
                        media = db.get(MediaFile, file_id)
                        if media is not None:
                            source_path = media.path
                            old_thumbnail = media.thumbnail or ""
                            media_type = media.media_type or "image"
                    self._increment(current=Path(source_path).name if source_path else f"#{file_id}")
                    new_thumbnail = ""
                    thumbnail_ok = False
                    try:
                        if not source_path or not Path(source_path).is_file():
                            raise FileNotFoundError("Исходный файл недоступен.")
                        if media_type == "video":
                            new_thumbnail = create_video_thumbnail(source_path, int(file_id), frame_time=0.2)
                        else:
                            new_thumbnail = create_media_thumbnail(
                                source_path, int(file_id), max_side=512, quality=80,
                            )
                        thumbnail_ok = True
                    except Exception as exc:
                        self._increment(thumbnail_errors=1, last_error=f"#{file_id}: миниатюра: {exc}")

                    ocr_text = ""
                    ocr_status = "unavailable"
                    ocr_message = ""
                    ocr_blocks: list[dict] = []
                    try:
                        if media_type != "image":
                            ocr_status, ocr_message = "skipped", "Видео-постер обновлён; OCR выполняется по кадрам видео на этапе анализа."
                        elif not settings.enable_ocr:
                            ocr_status, ocr_message = "skipped", "OCR отключён в настройках."
                        elif source_path and Path(source_path).is_file():
                            ocr_text, ocr_status, ocr_message, ocr_blocks = extract_ocr_blocks_detailed(source_path)
                        else:
                            ocr_message = "Исходный файл недоступен."
                    except Exception as exc:
                        ocr_status, ocr_message = "error", str(exc)

                    with SessionLocal() as db:
                        media = db.get(MediaFile, file_id)
                        if media is not None:
                            previous_thumbnail = media.thumbnail or old_thumbnail
                            if thumbnail_ok:
                                media.thumbnail = Path(new_thumbnail).name
                            if ocr_status == "completed":
                                media.ocr_text = normalize_ocr_text(ocr_text)
                                db.query(MediaOCRBlock).filter(
                                    MediaOCRBlock.media_id == file_id
                                ).delete(synchronize_session=False)
                                for block in ocr_blocks:
                                    db.add(MediaOCRBlock(
                                        media_id=file_id,
                                        text=normalize_ocr_text(block.get("text"))[:4000],
                                        x=float(block.get("x") or 0),
                                        y=float(block.get("y") or 0),
                                        width=float(block.get("width") or 0),
                                        height=float(block.get("height") or 0),
                                        confidence=float(block.get("confidence") or 0),
                                    ))
                            elif ocr_status == "skipped":
                                self._increment(ocr_skipped=1)
                            else:
                                self._increment(ocr_errors=1, last_error=f"#{file_id}: OCR: {ocr_message}")
                            db.commit()
                            if thumbnail_ok and previous_thumbnail:
                                old_path = (thumb_dir / Path(previous_thumbnail).name).resolve()
                                if old_path.parent == thumb_dir and old_path.name != Path(new_thumbnail).name:
                                    try:
                                        old_path.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                    # Remove legacy 768px analysis JPEGs left by earlier versions.
                    try:
                        (resolve_data_path(settings.data_dir) / "analysis_previews" / f"{file_id}.jpg").unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._increment(processed=1)
                    processed_since_gc += 1
                    # Bound Python object retention across long-running 100k-file jobs.
                    if processed_since_gc >= 32 or should_collect_image_garbage(source_path) or Path(source_path).suffix.lower() in {
                        ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".pef", ".srw",
                    }:
                        gc.collect()
                        processed_since_gc = 0
            with self._lock:
                from datetime import datetime
                self._state["running"] = False
                self._state["current"] = ""
                self._state["finished_at"] = datetime.utcnow().isoformat()
        except Exception as exc:
            with self._lock:
                from datetime import datetime
                self._state["running"] = False
                self._state["current"] = ""
                self._state["last_error"] = str(exc)
                self._state["finished_at"] = datetime.utcnow().isoformat()
        finally:
            gc.collect()


preview_ocr_rebuild_worker = PreviewOCRRebuildWorker()
