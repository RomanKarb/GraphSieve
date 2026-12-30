# Architecture overview

## Runtime components

```text
Browser (desktop / phone on trusted LAN)
            |
            v
      React + Vite preview
            |
            | /api and /ws proxy
            v
      FastAPI (loopback)
       |      |       |
       |      |       +--> Ollama (local models)
       |      +----------> Processing worker / FFmpeg / faster-whisper / Tesseract
       |
       +--> SQLite metadata + auth
       +--> Qdrant Local vectors
       +--> Kuzu graph
```

The Windows launcher supervises the backend and frontend preview processes. The browser talks to the client port. In the LAN mode, the client preview server is the LAN entry point; the backend API is intended to remain bound to loopback.

## Code modules

The frontend keeps the application shell and shared page routing in `frontend/src/App.tsx`. Shared page identifiers, navigation labels and page subtitles live in `frontend/src/navigation.ts`. Large interactive screens are separated into `frontend/src/pages/` (processing, model management, knowledge graph and map), while gallery image caching, lazy loading and the media viewer live in `frontend/src/components/PhotoArchive.tsx`. The stylesheet entry point imports ordered files from `frontend/src/styles/` so feature styles can evolve independently without changing cascade order.

The backend worker is split by responsibility: `backend/app/workers/processor.py` owns queue lifecycle, pause/resume and job orchestration; `backend/app/workers/processing_pipeline.py` contains per-file stage execution, durable stage checkpoints, video analysis, grouping and indexing. Face detection/alignment lives in `backend/app/services/face_engine.py`; the separate `backend/app/workers/face_worker.py` owns durable SFace stage-8 vectorization, profile clustering and feedback re-evaluation. The cached OpenStreetMap tile endpoint is isolated in `backend/app/api/map_routes.py`; the main API router includes it alongside the remaining API route groups.

## Data responsibilities

- **SQLite / SQLAlchemy:** users, sessions, catalogs, media records, groups, jobs, and application metadata.
- **Qdrant Local:** vector representations used by semantic retrieval.
- **Kuzu:** relationships among files, folders, topics, events, and groups.
- **Filesystem:** original media remains in user-selected source folders; generated thumbnails, frames, databases, and secrets live in the application data directory unless configured elsewhere.
- **Ollama:** local inference for configured text and vision models. Model names are configurable; not every Ollama model supports images or embeddings.

## Processing pipeline

1. Scan configured folders and identify supported file types.
2. Resolve metadata and compute a content hash for duplicate detection.
3. Extract image metadata or video metadata/key frames; optional YuNet face detection and alignment are recorded during stage 3.
4. Run configured vision, OCR, and speech-to-text stages when available.
5. Persist descriptions, transcript segments, tags, and timestamps.
6. Update vector and graph indexes.
7. Make indexed records available to gallery, filters, groups, search, calendar, and chat.
8. The supplemental face worker vectorizes only previously detected faces with SFace and groups them into persistent people profiles.

Tasks are persisted so unfinished work can be recovered after restart. Long model calls are not safely interruptible in the middle; pause/stop is applied at task boundaries.

## Authentication boundary

The first owner is bootstrapped locally. Accounts have roles (`owner`, `admin`, `viewer`). Passwords are hashed; access tokens are short-lived; refresh tokens rotate and are stored as hashes. Protected API routes and media content require an authenticated session. Mutating API calls require an access bearer token and an allowed role, with narrowly scoped self-service account operations.

This describes the current implementation, not a security certification. Review `SECURITY.md` before enabling LAN access.

## Background workload policies

The full-drive `DiscoveryManager` is a manually started, throttled traversal with pause/resume/stop controls. `CatalogWatcher` is a separate low-overhead filesystem-event observer scoped to enabled catalogs. New-folder registration, automatic AI analysis, automatic group creation, and automatic group filling are independent settings. Workload presets only set initial values; each policy can subsequently be changed individually. The discovery and AI workers persist records/jobs so committed progress survives restarts.

## 18+ privacy boundary

File-level privacy flags, protected-group membership, account permission, optional group password, and optional global vault unlock are evaluated on the backend. The decision is applied to metadata responses, search, graph/calendar views, thumbnails, and original-media delivery. Unlocks are scoped to a user session and expire. Deleting a protected group or removing a membership does not clear a media-level adult flag. Automated classification remains probabilistic and requires human review for uncertain cases.

## Important constraints

- The application currently uses one shared media library for all accounts; per-user ACLs are implemented for protected 18+ groups only, not for every ordinary album/group.
- Event relationships are candidates based mainly on available metadata and folder context.
- Current image semantic vectors are derived from text descriptions/context rather than a complete raw-image embedding pipeline.
- Face recognition is implemented locally with YuNet + SFace; it stores aligned crops, normalized embeddings, user-managed profiles, ignored regions and verification feedback. See `docs/FACES.md` for the separate stage-8 queue and its current thresholds.
