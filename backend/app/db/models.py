# SPDX-License-Identifier: GPL-3.0-only
from datetime import datetime
from sqlalchemy import String, Text, DateTime, Integer, Float, Boolean, ForeignKey, UniqueConstraint, LargeBinary, Index
from sqlalchemy.orm import Mapped, mapped_column
from app.db.database import Base

class Catalog(Base):
    __tablename__ = "catalogs"
    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String(4096), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    recursive: Mapped[bool] = mapped_column(Boolean, default=True)
    watch: Mapped[bool] = mapped_column(Boolean, default=False)
    scan_status: Mapped[str] = mapped_column(String(30), default="idle")
    scan_seen: Mapped[int] = mapped_column(Integer, default=0)
    scan_added: Mapped[int] = mapped_column(Integer, default=0)
    scan_errors: Mapped[int] = mapped_column(Integer, default=0)
    scan_error: Mapped[str] = mapped_column(Text, default="")
    auto_discovered: Mapped[bool] = mapped_column(Boolean, default=False)
    parent_catalog_id: Mapped[int | None] = mapped_column(ForeignKey("catalogs.id", ondelete="SET NULL"), nullable=True)
    last_scanned_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class MediaFile(Base):
    __tablename__ = "media_files"
    __table_args__ = (
        UniqueConstraint("path", name="uq_media_path"),
        Index("ix_media_created_type_status", "created_at", "media_type", "status"),
        Index("ix_media_type_nsfw_created", "media_type", "is_nsfw", "created_at"),
        Index("ix_media_status_created", "status", "created_at"),
        Index("ix_media_nsfw_created", "is_nsfw", "created_at"),
        Index("ix_media_path_status", "path", "status"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(String(4096), index=True)
    name: Mapped[str] = mapped_column(String(512))
    extension: Mapped[str] = mapped_column(String(20), index=True)
    media_type: Mapped[str] = mapped_column(String(20), index=True)
    size: Mapped[int] = mapped_column(Integer, default=0)
    mtime: Mapped[float] = mapped_column(Float, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    fast_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    perceptual_hash: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    visual_embedding_status: Mapped[str] = mapped_column(String(20), default="disabled")
    adult_detector_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    nsfw_nudenet_score: Mapped[float] = mapped_column(Float, default=0.0)
    nsfw_llm_score: Mapped[float] = mapped_column(Float, default=0.0)
    nsfw_final_score: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    is_nsfw: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    nsfw_category: Mapped[str] = mapped_column(String(40), default="unknown")
    ai_media_type: Mapped[str] = mapped_column(String(80), default="")
    location_country: Mapped[str] = mapped_column(String(120), default="")
    location_region: Mapped[str] = mapped_column(String(160), default="")
    location_city: Mapped[str] = mapped_column(String(160), default="")
    location_label: Mapped[str] = mapped_column(String(255), default="")
    hash_status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    content_fingerprint: Mapped[str] = mapped_column(String(160), default="", index=True)
    analysis_fingerprint: Mapped[str] = mapped_column(String(160), default="")
    duplicate_of: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    date_source: Mapped[str] = mapped_column(String(40), default="unknown")
    duration: Mapped[float] = mapped_column(Float, default=0)
    is_raw: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    audio_title: Mapped[str] = mapped_column(String(512), default="")
    audio_artist: Mapped[str] = mapped_column(String(512), default="")
    audio_album: Mapped[str] = mapped_column(String(512), default="")
    audio_genre: Mapped[str] = mapped_column(String(255), default="")
    audio_year: Mapped[str] = mapped_column(String(32), default="")
    audio_type: Mapped[str] = mapped_column(String(80), default="")
    audio_metadata: Mapped[str] = mapped_column(Text, default="{}")
    audio_features: Mapped[str] = mapped_column(Text, default="{}")
    audio_bpm: Mapped[float | None] = mapped_column(Float, nullable=True)
    audio_key: Mapped[str] = mapped_column(String(16), default="")
    audio_scale: Mapped[str] = mapped_column(String(16), default="")
    audio_mood: Mapped[str] = mapped_column(String(255), default="")
    audio_energy: Mapped[float] = mapped_column(Float, default=0.0)
    audio_rms: Mapped[float] = mapped_column(Float, default=0.0)
    audio_spectral_centroid: Mapped[float] = mapped_column(Float, default=0.0)
    audio_sample_rate: Mapped[int] = mapped_column(Integer, default=0)
    audio_bitrate: Mapped[int] = mapped_column(Integer, default=0)
    audio_has_vocals: Mapped[bool] = mapped_column(Boolean, default=False)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    gps_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    gps_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    stage: Mapped[str] = mapped_column(String(50), default="queued")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    description: Mapped[str] = mapped_column(Text, default="")
    transcript: Mapped[str] = mapped_column(Text, default="")
    ocr_text: Mapped[str] = mapped_column(Text, default="")
    tags: Mapped[str] = mapped_column(Text, default="[]")
    objects: Mapped[str] = mapped_column(Text, default="[]")
    scene: Mapped[str] = mapped_column(String(255), default="")
    semantic_note: Mapped[str] = mapped_column(Text, default="")
    analysis_quality: Mapped[str] = mapped_column(String(24), default="complete")
    analysis_error: Mapped[str] = mapped_column(Text, default="")
    ai_raw_response: Mapped[str] = mapped_column(Text, default="")
    source_metadata: Mapped[str] = mapped_column(Text, default="{}")
    face_count: Mapped[int] = mapped_column(Integer, default=0)
    is_adult: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    adult_classification: Mapped[str] = mapped_column(String(30), default="unknown")
    adult_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    adult_reason: Mapped[str] = mapped_column(Text, default="")
    adult_source: Mapped[str] = mapped_column(String(30), default="none")
    is_missing: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_favorite: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    thumbnail: Mapped[str] = mapped_column(String(4096), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    analyzed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class MediaOCRBlock(Base):
    """Normalized OCR text rectangles. Coordinates are fractions of the original image size."""
    __tablename__ = "media_ocr_blocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(Text, default="")
    x: Mapped[float] = mapped_column(Float, default=0.0)
    y: Mapped[float] = mapped_column(Float, default=0.0)
    width: Mapped[float] = mapped_column(Float, default=0.0)
    height: Mapped[float] = mapped_column(Float, default=0.0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)


class MediaObjectBox(Base):
    """Semantic object rectangles from Vision. Coordinates are fractions of the original image size."""
    __tablename__ = "media_object_boxes"
    id: Mapped[int] = mapped_column(primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    x: Mapped[float] = mapped_column(Float, default=0.0)
    y: Mapped[float] = mapped_column(Float, default=0.0)
    width: Mapped[float] = mapped_column(Float, default=0.0)
    height: Mapped[float] = mapped_column(Float, default=0.0)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)


class TranscriptSegment(Base):
    """Timestamped Whisper segment for accurate phrase search and video seeking."""
    __tablename__ = "transcript_segments"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    start_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    end_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    text: Mapped[str] = mapped_column(Text, default="")
    speaker: Mapped[str] = mapped_column(String(80), default="")


class GeocodeCache(Base):
    __tablename__ = "geocode_cache"
    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    country: Mapped[str] = mapped_column(String(120), default="")
    region: Mapped[str] = mapped_column(String(160), default="")
    city: Mapped[str] = mapped_column(String(160), default="")
    label: Mapped[str] = mapped_column(String(512), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Group(Base):
    __tablename__ = "groups"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(30), default="semantic")
    rules: Mapped[str] = mapped_column(Text, default="")
    auto_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    threshold: Mapped[float] = mapped_column(Float, default=0.65)
    is_adult: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    adult_access_mode: Mapped[str] = mapped_column(String(30), default="owner_admin")
    password_hash: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_auto_generated: Mapped[bool] = mapped_column(Boolean, default=False)
    is_user_modified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_created_from: Mapped[str] = mapped_column(String(4096), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class GroupFile(Base):
    __tablename__ = "group_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(30), default="manual")

class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    stage: Mapped[str] = mapped_column(String(50), default="queued")
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    worker_id: Mapped[str] = mapped_column(String(80), default="")

class ProcessingStageRecord(Base):
    """Durable per-file progress for the seven-step AI pipeline."""
    __tablename__ = "processing_stage_records"
    __table_args__ = (UniqueConstraint("job_id", "stage_index", name="uq_processing_stage_job_index"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), index=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    stage_index: Mapped[int] = mapped_column(Integer, index=True)
    stage_key: Mapped[str] = mapped_column(String(50), default="")
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    recovery_status: Mapped[str] = mapped_column(String(24), default="pending")
    recovery_message: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class HashJob(Base):
    """Durable lightweight hashing queue, independent from expensive AI analysis."""
    __tablename__ = "hash_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    queue_ai: Mapped[bool] = mapped_column(Boolean, default=False)
    perceptual_only: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str] = mapped_column(Text, default="")
    worker_id: Mapped[str] = mapped_column(String(80), default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class VisualEmbeddingJob(Base):
    """Persistent backfill queue for the optional cross-modal visual index."""
    __tablename__ = "visual_embedding_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    model_fingerprint: Mapped[str] = mapped_column(String(160), default="")
    retry_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class NudeDetectionJob(Base):
    """Persistent opt-in local nudity-evidence detection queue."""
    __tablename__ = "nude_detection_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    model_fingerprint: Mapped[str] = mapped_column(String(160), default="")
    retry_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(512))
    date_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    date_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(30), default="folder-date")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class MediaEvent(Base):
    __tablename__ = "media_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"), index=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.5)

class FaceRegion(Base):
    __tablename__ = "face_regions"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    face_index: Mapped[int] = mapped_column(Integer, default=0)
    x: Mapped[int] = mapped_column(Integer, default=0)
    y: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    anonymous_cluster: Mapped[str] = mapped_column(String(80), default="")
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("face_profiles.id", ondelete="SET NULL"), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="detected", index=True)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    frame_time: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    landmarks: Mapped[str] = mapped_column(Text, default="[]")
    thumbnail_path: Mapped[str] = mapped_column(String(1024), default="")
    aligned_path: Mapped[str] = mapped_column(String(1024), default="")
    aligned_crop: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    detector_version: Mapped[str] = mapped_column(String(40), default="legacy")
    feature: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    feature_dim: Mapped[int] = mapped_column(Integer, default=0)
    feature_model: Mapped[str] = mapped_column(String(100), default="")
    # Non-keyframe observations in videos point to one of the retained keyfaces.
    keyface_id: Mapped[int | None] = mapped_column(ForeignKey("face_regions.id", ondelete="SET NULL"), nullable=True, index=True)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_single: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_single_passerby: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    sharpness: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class FaceProfile(Base):
    __tablename__ = "face_profiles"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="", index=True)
    manual_name: Mapped[bool] = mapped_column(Boolean, default=False)
    centroid: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_single: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    is_single_passerby: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class IgnoredFace(Base):
    __tablename__ = "ignored_faces"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    frame_time: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    x: Mapped[int] = mapped_column(Integer, default=0)
    y: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

class FaceScanJob(Base):
    __tablename__ = "face_scan_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(512))
    role: Mapped[str] = mapped_column(String(20), default="viewer", index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    can_view_adult: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(255), default="Browser")
    ip_address: Mapped[str] = mapped_column(String(80), default="")
    user_agent: Mapped[str] = mapped_column(String(512), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GroupPermission(Base):
    __tablename__ = "group_permissions"
    __table_args__ = (UniqueConstraint("group_id", "user_id", name="uq_group_permission"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    can_view: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AdultUnlock(Base):
    __tablename__ = "adult_unlocks"
    __table_args__ = (UniqueConstraint("session_id", name="uq_adult_unlock_session"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HiddenAlbumPermission(Base):
    """Explicit account allow-list for the private Hidden collection."""
    __tablename__ = "hidden_album_permissions"
    __table_args__ = (UniqueConstraint("user_id", name="uq_hidden_album_permission_user"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    can_view: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class HiddenAlbumUnlock(Base):
    """Short-lived, server-enforced Hidden collection unlock, scoped to one login session."""
    __tablename__ = "hidden_album_unlocks"
    __table_args__ = (UniqueConstraint("session_id", name="uq_hidden_album_unlock_session"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AdultSettingsUnlock(Base):
    """Short-lived server authorization to modify adult privacy settings."""
    __tablename__ = "adult_settings_unlocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class AdultMediaUnlock(Base):
    """Per-media authorization for the strict 18+ unlock mode."""
    __tablename__ = "adult_media_unlocks"
    __table_args__ = (UniqueConstraint("media_id", "session_id", name="uq_adult_media_unlock_session"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    media_id: Mapped[int] = mapped_column(ForeignKey("media_files.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GroupUnlock(Base):
    __tablename__ = "group_unlocks"
    __table_args__ = (UniqueConstraint("group_id", "session_id", name="uq_group_unlock_session"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="CASCADE"), index=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("auth_sessions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class UnlockAttempt(Base):
    """Persistent throttling for 18+ vault and protected-group password checks."""
    __tablename__ = "unlock_attempts"
    scope_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ArchiveGroupingState(Base):
    """Durable at-most-once generation state for one archive/catalog revision."""
    __tablename__ = "archive_grouping_states"
    scope_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    catalog_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    last_signature: Mapped[str] = mapped_column(String(64), default="")
    last_media_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(24), default="idle", index=True)
    force_requested: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    progress: Mapped[int] = mapped_column(Integer, default=0)
    total_vectors: Mapped[int] = mapped_column(Integer, default=0)
    processed_vectors: Mapped[int] = mapped_column(Integer, default=0)
    group_count: Mapped[int] = mapped_column(Integer, default=0)
    cluster_count: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class KnowledgeGraphBuildState(Base):
    """Durable progress for AI graph construction; one singleton row per library."""
    __tablename__ = "knowledge_graph_build_state"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    status: Mapped[str] = mapped_column(String(24), default="idle", index=True)
    total: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    catalogs_total: Mapped[int] = mapped_column(Integer, default=0)
    catalogs_processed: Mapped[int] = mapped_column(Integer, default=0)
    current_catalog_id: Mapped[int] = mapped_column(Integer, default=0)
    cursor_media_id: Mapped[int] = mapped_column(Integer, default=0)
    model: Mapped[str] = mapped_column(String(255), default="")
    mode: Mapped[str] = mapped_column(String(24), default="full")
    error: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AnalyticsSettings(Base):
    """Single local policy for anonymous processing-performance aggregates; enabled by default."""
    __tablename__ = "analytics_settings"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    collect_performance: Mapped[bool] = mapped_column(Boolean, default=True)
    collect_hardware: Mapped[bool] = mapped_column(Boolean, default=True)
    upload_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    hardware_profile: Mapped[str] = mapped_column(Text, default="{}")
    hardware_key: Mapped[str] = mapped_column(String(64), default="local")
    hardware_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Samples from the stage journal before this point are excluded from ETA.
    # Durable stage statuses/timestamps remain intact for processing history.
    performance_reset_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class FaceRecognitionSettings(Base):
    """Single local configuration document for YuNet/AdaFace face recognition."""
    __tablename__ = "face_recognition_settings"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SystemUpdateAnalytics(Base):
    """Local timing for successfully installed system versions; no device identity."""
    __tablename__ = "system_update_analytics"
    __table_args__ = (
        UniqueConstraint("attempt_id", name="uq_system_update_attempt"),
        Index("ix_system_update_completed", "completed_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False)
    completed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class ProcessingAnalyticsBucket(Base):
    """Aggregated timings only; deliberately no per-file IDs, paths, names or hashes."""
    __tablename__ = "processing_analytics_buckets"
    __table_args__ = (
        UniqueConstraint(
            "operation", "media_type", "size_bucket", "duration_bucket", "hardware_key",
            name="uq_processing_analytics_bucket",
        ),
        Index("ix_processing_analytics_operation", "operation", "media_type"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    operation: Mapped[str] = mapped_column(String(48), index=True)
    media_type: Mapped[str] = mapped_column(String(20), default="unknown")
    size_bucket: Mapped[str] = mapped_column(String(32), default="unknown")
    duration_bucket: Mapped[str] = mapped_column(String(32), default="not_applicable")
    hardware_key: Mapped[str] = mapped_column(String(64), default="local")
    sample_count: Mapped[int] = mapped_column(Integer, default=0)
    total_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    min_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    max_seconds: Mapped[float] = mapped_column(Float, default=0.0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
