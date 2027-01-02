# SPDX-License-Identifier: GPL-3.0-only
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "GraphSieve"
    database_url: str = "sqlite:///./data/rosh_memory.db"
    ollama_url: str = "http://127.0.0.1:11434"
    # Release the last-used model from RAM/VRAM shortly after inference.
    ollama_keep_alive: str = "15m"
    # Independent inference reasoning policies for each workload.
    vision_thinking: bool = False
    assistant_thinking: bool = True
    grouping_thinking: bool = False
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_collection: str = "media_memory"
    qdrant_local: bool = True
    qdrant_local_path: str = "./data/qdrant"
    kuzu_path: str = "./data/graph"
    data_dir: str = "./data"
    scan_extensions: str = ".jpg,.jpeg,.png,.webp,.bmp,.gif,.tif,.tiff,.heic,.cr2,.cr3,.nef,.arw,.dng,.orf,.rw2,.raf,.pef,.srw,.mp4,.mov,.mkv,.avi,.webm,.m4v,.3gp,.mts,.m2ts,.mp3,.wav,.flac,.ogg,.opus,.m4a,.aac,.wma,.aiff"
    vision_model: str = "qwen2.5vl:3b"
    # Bounded source render for Vision, SigLIP and local NSFW scoring.
    vision_image_size: int = 896
    text_model: str = "qwen2.5:7b"
    # Empty keeps backward compatibility by using text_model for chat/self-healing.
    chat_model: str = ""
    embedding_model: str = "nomic-embed-text"
    whisper_model: str = "small"
    video_frame_interval: int = 12
    video_max_frames: int = 20
    max_concurrent_tasks: int = 1
    enable_ocr: bool = True
    ocr_profile: str = "auto"  # auto | fast | balanced | maximum
    enable_face_detection: bool = False
    face_similarity_threshold: int = 8
    auto_grouping: bool = True
    # Background operation policies are independent; presets only provide defaults.
    workload_preset: str = "media_server"
    monitor_folders: bool = True
    auto_discover_folders: bool = False
    auto_ai_analysis: bool = False
    auto_create_groups: bool = True
    auto_fill_groups: bool = True
    # After three per-stage attempts, hold later stages until the operator retries/resets.
    block_analysis_on_stage_errors: bool = True
    auto_classify_adult: bool = True
    adult_classification_threshold: float = 0.86
    adult_shield_enabled: bool = True
    adult_password_required: bool = False
    adult_vault_password_hash: str = ""
    # show | hidden_only | hide_everywhere; enforced before API serialization.
    adult_visibility_mode: str = "show"
    adult_unlock_mode: str = "session"  # session | per_media
    adult_unlock_minutes: int = 20
    adult_pin_hash: str = ""
    adult_settings_auth_mode: str = "owner_password"  # pin | owner_password
    hidden_album_pin_hash: str = ""
    hidden_album_unlock_mode: str = "page"  # page | timed
    hidden_album_unlock_minutes: int = 20
    discovery_throttle_ms: int = 20
    monitor_debounce_seconds: float = 2.0
    low_resource_mode: bool = True
    # Optional advanced local media intelligence. Disabled by default to keep installs lightweight.
    enable_scene_detection: bool = True
    scene_detection_threshold: float = 27.0
    scene_min_seconds: float = 1.0
    enable_perceptual_hash: bool = True
    enable_nudenet: bool = False
    nudenet_threshold: float = 0.78
    nsfw_score_threshold: int = 60
    enable_ollama_nsfw_review: bool = True
    nsfw_ollama_full_check: bool = False
    enable_reverse_geocoding: bool = False
    enable_siglip: bool = True
    siglip_model: str = "google/siglip2-base-patch16-256"
    siglip_device: str = "auto"
    # auto | cpu | gpu | balanced. GPU is used only by compatible workloads.
    compute_device_mode: str = "auto"
    resource_cpu_limit: int = 88
    resource_memory_limit: int = 92
    resource_gpu_free_mb: int = 700
    pause_heavy_on_pressure: bool = True
    full_scan_include_removable: bool = True
    max_file_size_mb: int = 8192
    tesseract_cmd: str = ""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

settings = Settings()


def resolve_data_path(value: str) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    # Relative runtime paths are anchored to backend/, never to the user's shell cwd.
    return (Path(__file__).resolve().parents[2] / path).resolve()

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]