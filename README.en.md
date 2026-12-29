# RoSH Memory


## Localization, appearance and backups

- Interface preferences include dark, light and system themes, plus a custom accent color.
- Russian and English translation dictionaries use stable keys; developers can add locale JSON files. Custom locale JSON is validated and saved in the current browser profile. See [Localization](docs/LOCALIZATION.md).
- Scheduled/on-demand backups preserve the application database, media catalog structure, groups, permissions, graph/vector indexes, settings and SHA-256 fingerprints. Original media files are not copied. Optional AES-256-GCM encryption is available. See [Backups](docs/BACKUPS.md).

**A local-first AI library for photos, videos, and personal memories.** RoSH Memory indexes media folders, extracts metadata, transcribes audio, and provides semantic and graph-based discovery through a browser UI available on the host computer and (optionally) on a trusted local network.

[Русская версия](README.md) · [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) · [Publishing on GitHub](GITHUB_PUBLISHING.md)

> **Project status: pre-release (0.10.0).** The project is under active development. Back up important data before using it. Compatibility and performance depend on the operating system, hardware, codecs, and selected AI models.

## Features

- Index photos and videos from multiple folders and drives without moving originals.
- Extract EXIF, timestamps, dimensions, GPS, and video metadata.
- Analyze photos and selected video frames with local Ollama vision models; PySceneDetect can select representative scene frames.
- Extract audio and transcribe speech using `faster-whisper`.
- Optional OCR through Tesseract OCR.
- SQLite metadata store, Qdrant vector search, and Kuzu knowledge graph.
- Search filenames, paths, descriptions, OCR text, transcripts, and semantic vectors.
- Smart groups, date-based event candidates, calendar, gallery, graph view, and AI Memory Chat over indexed data.
- Background processing queue with retry and recovery of unfinished jobs.
- Throttled full-drive media discovery with pause, resume, and stop controls.
- Independent settings for filesystem monitoring, new-folder discovery, AI analysis, automatic group creation, and group filling.
- Workload presets (`server_full`, `balanced`, `quiet`, `media_server`, and `manual`) that can be customized individually.
- Protected 18+ vault and groups, file-level privacy flags, per-user permissions, and optional password unlock.
- Multiple accounts with `owner`, `admin`, and `viewer` roles.
- Optional LAN access from phones and other devices.
- Windows Explorer context-menu integration.

## Architecture

| Component | Technology |
|---|---|
| Backend | Python 3.12+, FastAPI, SQLAlchemy |
| Web UI | React 18, TypeScript, Vite |
| Primary database | SQLite by default |
| Vector store | Qdrant Local |
| Graph database | Kuzu |
| Local AI runtime | Ollama |
| Video processing | FFmpeg / ffprobe |
| Speech recognition | faster-whisper |
| OCR | Tesseract OCR (optional) |

See [architecture](docs/ARCHITECTURE.md) and [workload policies and presets](docs/WORKLOAD_POLICIES.md).

## Windows quick start (Windows 10/11 x64)

### Requirements

- Windows 10 or Windows 11, x64.
- Node.js 22 or newer (current LTS recommended).
- Internet access for the initial setup and model downloads.
- Ollama for AI features.
- FFmpeg and `ffprobe` for video processing.
- Tesseract OCR is optional.

You do not need to install Python manually. `УСТАНОВИТЬ.bat` downloads a project-local Python runtime into `.runtime` and creates `backend/.venv`. Node.js, FFmpeg, Tesseract, and Ollama are installed separately.

### Install and run

1. Clone the repository:
   ```powershell
   git clone https://github.com/OWNER/REPOSITORY.git
   cd REPOSITORY
   ```
2. Install Node.js. Install FFmpeg and add `ffmpeg.exe` and `ffprobe.exe` to `PATH` if you need video processing.
3. Install Ollama: <https://ollama.com/download>.
4. Run `УСТАНОВИТЬ.bat` from the project root.
5. Run `ЗАПУСТИТЬ.bat`.
6. The browser opens at `http://127.0.0.1:5173` unless the client port was changed.
7. Create the owner account locally, then add other accounts from the admin UI.
8. Add your media folders in **Catalogs**.

Only two main BAT launchers are provided:

- `УСТАНОВИТЬ.bat` installs the project-local Python runtime and dependencies.
- `ЗАПУСТИТЬ.bat` starts the background service and opens the web UI.

Stop the service in **Settings → RoSH Memory background service → Stop**. Windows Explorer integration can also be installed or removed from Settings.

Do not delete `.runtime`, `backend/.venv`, `frontend/node_modules`, or `backend/data` when updating the source code.

## Background operation and workload presets

Full-drive discovery is started manually from **Settings → Discover media on disks**. It scans available fixed drives and optionally removable drives. You can pause, resume, or stop it; committed records remain saved. Windows/system, development, and application-runtime folders are excluded.

Background policies are independent:

| Policy | Behaviour |
|---|---|
| Watch connected catalogs | Uses debounced filesystem events to track changes under selected roots. |
| Register new folders automatically | Registers newly-created subfolders under watched roots. |
| Automatically analyze new/changed media | Queues AI analysis; heavy model work is processed sequentially. |
| Create groups automatically | Creates folder collections and reusable semantic groups proposed by the local AI model. |
| Fill groups automatically | Adds matching media to existing folder and semantic groups. |
| Low-resource mode | Reduces worker/discovery throughput; an active model call finishes at a safe task boundary. |

Presets are starting configurations, not locked modes:

| Preset | Purpose |
|---|---|
| `server_full` | Continuous monitoring, new-folder registration, AI analysis, and group automation. For a dedicated server with sufficient resources. |
| `balanced` | Automatic processing with throttling and sequential AI work. |
| `quiet` | Lightweight monitoring; AI and groups can be run separately. |
| `media_server` | Prioritizes serving already indexed media; automatic AI is disabled. |
| `manual` | No continuous monitoring or automatic AI; add catalogs and start analysis manually. |

After applying a preset, change individual policies as needed. Rescans reconcile existing records without creating duplicate media rows and apply newly enabled privacy/group rules.

## 18+ protection and private groups

Protection is enforced by the backend, not just by a visual overlay:

- Individual media can be manually marked as 18+ regardless of group membership.
- Explicit folder markers such as `18+`, `NSFW`, and `adult` protect media found inside those paths.
- Positive local-AI detections are marked as adult; uncertain positive results remain hidden for review.
- Removing media from a protected group or deleting that group does not clear a file-level privacy flag.
- The owner grants each account permission to view adult media. A protected group can additionally be limited to owner/admin, selected users, or a separate group password.
- The global adult vault supports an optional password and temporary session unlock. Locked placeholders do not expose filenames, paths, descriptions, or thumbnails.
- The access check covers gallery, search, calendar, graph, groups, thumbnails, and direct original-media URLs.

Automated classification is probabilistic: it can miss material or produce false positives. Manually mark sensitive items and review uncertain detections. Do not treat this feature as legal or age-moderation certification.

**Note:** the media library and ordinary groups are shared across accounts. Per-user ACLs currently apply to protected 18+ groups, not to every ordinary album or collection.

## Ollama models

Example models to pull:

```powershell
ollama pull llava:7b
ollama pull qwen2.5:7b
ollama pull nomic-embed-text
```

Model names can be changed in the UI. The selected vision model must support images. Model weights have their own licenses and terms; they are not covered by the RoSH Memory license.

The first `faster-whisper` run may download a speech-recognition model. Once downloaded, inference is performed locally.

## LAN access

Create the owner account on the host using `127.0.0.1` first. Then enable LAN access in **Settings → Local network and server address**, choose an available client port, apply the settings, and restart the service. Open the displayed address on a device connected to the same trusted Wi-Fi/LAN.

The backend API remains bound to loopback by default; only the web client port is exposed to the LAN and proxies API requests locally. Do not forward the port from your router to the public internet. Plain HTTP does not encrypt LAN traffic. Use a VPN and HTTPS/TLS for untrusted networks.

## Data and privacy

Application data is stored in `backend/data/` by default (SQLite database, Qdrant files, Kuzu graph, thumbnails, extracted frames, and the local authentication signing secret). Original media stays in the source folders. Descriptions, OCR text, transcripts, embeddings, thumbnails, and metadata are stored locally by the application.

To move application data to another drive, copy `backend/.env.example` to `backend/.env` before the first start and update `DATA_DIR`, `DATABASE_URL`, `QDRANT_LOCAL_PATH`, and `KUZU_PATH`. The real `.env` and `backend/data/` are excluded from Git.

Read [docs/PRIVACY.md](docs/PRIVACY.md) and [SECURITY.md](SECURITY.md). Never commit private media, database files, secrets, or transcripts.

## Known limitations

- AI Memory Chat uses indexed descriptions, OCR, and transcripts; results may be incomplete before indexing finishes.
- Event candidates rely mainly on folder context and dates and are not guaranteed to represent real-world events accurately.
- Current image vectors are based on text descriptions/context, not a general raw-pixel image embedding pipeline.
- Face detection is disabled by default. It detects face regions but does not identify people or reliably cluster the same person across different photos.
- OCR requires a separate Tesseract installation and language data.
- Video processing requires FFmpeg and ffprobe in `PATH`.
- All accounts currently use one shared media library. Per-user ACLs are available for protected 18+ groups; ordinary groups remain shared.
- Authentication and LAN access have not undergone an independent professional security audit. Do not expose the app directly to the public internet.
- The bundled installer and background launcher target Windows. Manual backend/frontend development on other operating systems may be possible but is not a supported installer path.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).

Basic checks:

```powershell
python -m compileall -q service.py backend/app desktop/windows
cd frontend
npm install
npm run build
```

GitHub Actions runs syntax and frontend build checks on pushes and pull requests. Full integration tests involving Ollama, Qdrant/Kuzu, FFmpeg, and Windows Explorer require their respective environments and are not currently part of CI.

## Publishing on GitHub

Before the first public push, review the staged files, replace the `OWNER/REPOSITORY` URL placeholders, and enable private vulnerability reporting. See [GITHUB_PUBLISHING.md](GITHUB_PUBLISHING.md) for the checklist.

## License

RoSH Memory source code is distributed under **GNU General Public License v3.0 only (GPL-3.0-only)**. See [LICENSE](LICENSE) for the complete license text.

Third-party packages, Ollama, FFmpeg, Tesseract, and downloaded AI models are licensed separately. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). The project license does not grant rights to any user's photos, videos, documents, or other personal data.

### Navigation, privacy, and automation 0.7.0

Every application section has a direct URL: `/overview`, `/gallery`, `/catalogs`, `/groups`, `/search`, `/memory-chat`, `/timeline`, `/duplicates`, `/knowledge-graph`, `/faces`, `/processing`, `/models`, `/settings`, and `/accounts`. Deep links survive refreshes. Page transitions use Framer Motion. Interactive controls share a consistent size and focus/hover behavior; checkboxes, switches, and sliders use custom styling. Service shutdown uses a supervisor signal with a scoped fallback for this project instance.

See [`docs/ROUTES.md`](docs/ROUTES.md) for frontend routes and access levels.


Release 0.7.0 adds configurable discovery/monitoring/AI/group policies and protected 18+ media workflows. See the 0.7.0 changelog entry and privacy guide for details.

Release 0.10.0 adds scene-aware video sampling, perceptual hashes, adaptive resource scheduling, optional NudeNet and a persistent SigLIP visual index. Release 0.9.0 separated discovery, hashing and AI analysis into durable stages. See `docs/PROCESSING_PIPELINE.md`.


## Durable media pipeline (0.10.0)

Discovery, hashing and AI inference are independent stages. A persistent SQLite hash queue computes XXH3-128 (with a safe BLAKE2b fallback) and SHA-256 in one streaming pass. Automatic AI jobs are enqueued only after hashing succeeds. Existing library records without hashes are backfilled at startup without forcing re-analysis of already analyzed media. Original files are never moved or renamed.


## Processing pipeline (0.10.0)

File discovery, hashing and AI analysis are separate stages. A persistent SQLite queue computes streaming XXH3-128 and SHA-256 before optional AI inference. Existing records without hashes are backfilled without automatically re-running completed AI analysis. See [Processing pipeline](docs/PROCESSING_PIPELINE.md).


## 0.11.0 — Module manager and setup

Settings now use focused tabs. A local module manager discovers Ollama, Tesseract, FFmpeg/FFprobe, Python media packages, Kuzu and Embedded Qdrant; it supports custom paths, project-venv package management, allowlisted winget actions for selected Windows apps, audio-engine selection and hardware-based model recommendations. First owner creation opens a quick setup wizard. See [docs/MODULES.md](docs/MODULES.md).
