# Changelog

## 0.17.83 — Face recognition safeguards and idle model lifecycle

- SigLIP no longer imports PyTorch/Transformers while its queue is empty. It loads the framework only when a pending visual-embedding job exists, then unloads the model when the queue drains.
- NudeNet checks for queued work before importing its inference runtime, reuses one detector/client across the queue, and releases both when the queue drains.
- SigLIP status polling no longer imports PyTorch just to report CUDA state; an unloaded runtime is reported as not initialized.
- Ollama model release is synchronized with the shared inference slot and all active catalog/background stage leases, including the parallel FaceWorker and NudeNet queues.
- Whisper, RapidOCR, YuNet, AdaFace, SigLIP and NudeNet are released at the end of their respective queue/stage rather than between files.

## 0.17.89 — Catalog-stage model lifecycle and idle resource cleanup

- Ollama Vision, grouping, chat and embedding models are tracked and unloaded at catalog-stage boundaries instead of being pinned indefinitely.
- Models remain resident while the same stage processes all eligible catalog files; Stage 3 releases Whisper and RapidOCR, Stage 8 releases YuNet/AdaFace and VLM, and the final catalog barrier releases remaining Ollama models.
- The configured Ollama keep-alive is now honored as a fallback TTL; explicit stage cleanup is the primary release mechanism.
- SigLIP remains loaded while its independent visual-embedding queue has work and unloads when the queue drains or the module is disabled.
- Reduced idle polling for the Processor and hash worker to lower repeated database wakeups without disabling filesystem event monitoring.

## 0.17.88 ? Ordered face-quality response contract

- Removed model-generated face-region indices from VLM quality responses. Results are now paired with input crops by array order, preventing arbitrary hallucinated IDs from mapping a decision to the wrong face.
- Require exactly one quality result per input image, a boolean face-validity value and a numeric confidence; malformed responses are logged and cannot mutate face profiles.
- Kept the strict anatomical rule for face crops: an eye, nose or mouth must be visible; ears, skin, jaw, neck, shoulders and clothing alone are not faces.

## 0.17.87 ? Stricter face evidence and validated-pair gating

- Face quality review now evaluates only the actual crop and requires a visible central facial feature (eye, nose or mouth); skin, ear, jaw, neck, shoulder, clothing and nearby people outside the crop do not count as a face.
- Each VLM quality decision logs region ID, true/false result and confidence for later diagnostics.
- Pair-arbitration candidates are filtered before the review budget is applied; both profiles must have a high-confidence, positively validated face crop.
- Added regression tests for visible-face evidence and for preventing unvalidated shoulder/clothing profiles from entering pair arbitration.

## 0.17.86 ? Validated-face-only profile matching

- Stage 8 now records only high-confidence VLM-positive face crops as eligible samples for profile-to-profile arbitration.
- Candidate profile pairs are filtered before the VLM review limit is applied, so pairs without a positively validated face crop on both sides do not consume review slots.
- Pair comparison now asks only whether two already-validated faces belong to the same person; face validity is decided separately by the quality review.
- This prevents clothing/shoulder crops with deceptively similar AdaFace vectors from being used to merge person profiles.

## 0.17.85 ? Specialized face VLM schema fix

- Added an optional per-request system-prompt override to the Ollama client. Existing Stage-4 photo analysis keeps its current default instructions.
- Stage-8 face quality and pair arbitration now send a task-specific system prompt that requires the exact items / same_person JSON contract instead of the generic description/tags/objects photo-analysis schema.
- Face quality and pair review now log explicit schema-mismatch errors rather than silently treating a generic valid JSON object as a completed check.
- Added regression coverage ensuring a task-specific Vision system prompt takes precedence without changing the default generic Vision prompt.

## 0.17.84 ? Face VLM context-budget fix

- Resize face-review context crops to a bounded 384 px before sending them to Ollama Vision.
- Review at most two crops per quality request; split and retry a batch when Ollama reports context overflow.
- Compare exactly one best context crop from each profile during pair arbitration, avoiding requests that accidentally contain multiple samples from only one side.
- Retry oversized pair comparisons with smaller 256 px crops; failed comparisons leave profiles separate instead of guessing.
- Added regression checks for the 4K context-overflow detector and the VLM image/sample budgets.

## 0.17.83 ? Catalog face cleanup and stronger face review

- Hiding a catalog now clears its face regions, ignored detections, orphaned person profiles and unreferenced face crops while retaining original media and other analysis.
- Hidden catalogs no longer leave face cards or person names in face search; Stage 8 face scans are queued for a later restore.
- Deleting a catalog removes face records and crop files in addition to the existing media/vector/graph cleanup. Shared media and profiles used by other catalogs remain intact.
- Increased bounded VLM pair arbitration from 3 to 12 comparisons per batch and use original context crops for pair validation.
- Switched the default local vision model to qwen2.5vl:3b, avoiding silent VLM review failures when llava:7b is not installed.
- Added regression tests for shared profiles, restore queues, empty-profile cleanup and orphaned face crop pruning.

## 0.16.53 — Global face reconciliation and reliable updater handoff

- Stage 8 now uses the complete AdaFace embedding archive for global identity clustering, including already-clustered profiles and one-observation passerby profiles; singleton reconciliation compares against every known core identity, not only profiles touched by the current batch.
- Weak/small/profile observations remain soft-assigned only to frozen core centroids. Ambiguous or unmatched observations remain separate passerby profiles; weak faces do not become identity centroids.
- The detached updater WebSocket is confirmed listening before the old API/frontend are stopped. The browser reconnects directly to that bridge through handoff, ignores only genuinely mismatched attempt IDs, and no longer floods the stopped API with REST polling when the bridge is configured.
- Added regression coverage for global candidate-pool retention and two-stage face clustering.

## 0.11.4 — Sidebar, workspace menu and storage clarity

- Desktop sidebar is permanently pinned; hamburger and close controls are hidden above the mobile breakpoint.
- Mobile navigation retains the hamburger drawer and backdrop/close interactions.
- Workspace selector is now an actual dropdown with current-account details and a shortcut to user/access management.
- Sidebar storage card renamed to “Объём медиа в библиотеке”: its value is the sum of indexed original media file sizes (`media_files.size`), not application database/index disk usage. Removed the misleading decorative percentage bar.
- Live WebSocket connection no longer reconnects on every route navigation. Bursts of `library.changed` events are coalesced into one dashboard refresh after 2 seconds.
- Separate per-user libraries are not claimed as implemented: current media/catalog/group tables are global and lack tenant ownership. The UI explicitly discloses this rather than pretending accounts have isolated media.


## 0.11.3 — Scan reliability, batched realtime and accent consistency

- Fixed concurrent duplicate-path insertion during catalog scans using case-aware path reconciliation and SQLite SAVEPOINT recovery.
- A single conflicting or malformed file no longer aborts a long-running catalog scan; errors are isolated per file.
- Catalog scans now publish progress and batched library-change events approximately every two seconds, plus start/completion events.
- The frontend consumes catalog and full-disk discovery progress through the authenticated WebSocket and updates catalog/gallery views without per-file events.
- Added an indeterminate progress animation for scans where the total file count is unknown.
- Expanded accent-color token coverage for primary actions, active navigation, controls, switches, sliders, focus states, links and progress indicators.
- Added an idempotency regression test for repeated catalog scans.
- Removed local database state from the release archive; user data remains local and is not shipped.


## [0.11.2] - 2026-12-29

- Fixed Windows Explorer context-menu argument passing and authenticated local import bridge using a per-install secret.
- Added real-time WebSocket events for library changes, catalog scan progress and module installation logs.
- Added local project installation for whisper.cpp from official Windows x64 release assets.
- Added live installation logs to the first-run setup wizard and module settings.
- Python modules continue to install into the project virtual environment; external Windows installers retain their own supported installation locations.


## [0.11.1] - 2026-12-29

### Fixed
- Module installation and removal no longer assume that `pip` exists in the managed virtual environment.
- Prefer the project-local `.runtime/tools/uv.exe` and target the exact backend virtual environment with `uv pip --python`.
- Added a safe `ensurepip` fallback for manual installations without uv; it never targets global Python.
- Improved package-manager error messages and validate every package against the module allowlist.

## [0.11.0] - 2026-12-29

### Added
- Split Settings into focused tabs and added a dedicated Modules manager.
- Added module discovery for Ollama, Tesseract, FFmpeg/FFprobe, PySceneDetect, Faster-Whisper, WhisperX, Vosk, whisper.cpp, Kuzu, Embedded Qdrant, SigLIP and NudeNet.
- Added common Windows/PATH discovery, editable executable/model paths, persistent Ollama URL, safe project-venv package installation/removal, and optional winget install/uninstall for allowlisted external tools.
- Added hardware-aware model recommendations and a first-owner quick setup wizard.
- Added audio engine selection for Faster-Whisper, WhisperX, Vosk and whisper.cpp, with model/path prerequisites documented.
- Wired custom FFmpeg/FFprobe/Tesseract paths into media processing.
- Applied selected accent color to controls and active navigation; added broad light-theme overrides and proper system-theme detection.

### Changed
- Settings now have separate sub-tabs for processing, privacy and server maintenance.
- Protected core runtime/database packages from accidental uninstall.
- Module manager never deletes arbitrary folders; external programs are only managed through explicit allowlisted winget package IDs.

### Notes
- sherpa-onnx is listed as a candidate audio engine but is not yet selectable because its model-specific adapter is not implemented.
- SigLIP CUDA acceleration requires a PyTorch build compatible with the installed NVIDIA driver/CUDA runtime; the generic package installer may install a CPU build.
- Full frontend production build must be run on the target PC after `npm install`; this build environment has no npm dependency cache/network.


## [0.10.0] - 2026-12-29

### Added
- Added scene-aware FFmpeg video frame extraction with PySceneDetect and bounded sampling fallback.
- Added optional perceptual image hashes and near-duplicate frame suppression.
- Added opt-in multilingual SigLIP image/text embeddings, a separate Qdrant visual collection, visual text-to-image search, and a persistent backfill queue.
- Added CPU/RAM/NVIDIA VRAM resource monitoring and pressure-aware background scheduling.
- Added retry backoff for AI jobs, failed-hash retry action, visual duplicate review endpoint, and advanced processing controls.
- Added separate durable NudeNet queue for new and existing media; it does not rerun Ollama Vision or Whisper.
- Added pHash-only backfill jobs for existing images without recalculating SHA-256 or re-running AI.

### Changed
- Visual embedding backfill is independent from Ollama Vision and Whisper; rebuilding it does not repeat those analyses.
- Vector store operations are synchronized across AI and SigLIP workers.
- Analysis cache fingerprints include advanced model and media-processing settings.

## [0.9.0] - 2026-12-29

### Added
- Separate persistent SQLite hashing queue, independent from expensive AI inference.
- Streaming XXH3-128 (with BLAKE2b-128 fallback) and SHA-256 computed in one file pass.
- Exact duplicate detection and content fingerprints.
- Automatic hash-first flow for disk discovery, watched folders and manual imports.
- Automatic AI jobs are enqueued only after hashing succeeds.
- Startup backfill for older media records missing hashes, without forcing re-analysis of completed items.
- Worker lease/heartbeat metadata and recovery for abandoned jobs.
- Hash queue status API and processing-page metrics.
- Analysis fingerprints tied to content and selected model/task configuration.
- Processing pipeline architecture documentation and streaming hash test.

### Changed
- AI processor reuses SHA-256 from the hash stage rather than rereading the entire file.
- Retry and explicit queue actions invalidate the analysis fingerprint when a fresh analysis is requested.
- Project version updated to 0.9.0.


## [0.8.0] - 2026-12-29

- Added key-based localization infrastructure with Russian and English starter dictionaries and validated custom JSON language imports.
- Added browser-local dark/light/system themes and customizable accent color.
- Added scheduled and manual metadata/index backups with optional AES-256-GCM encryption and scrypt key derivation.
- Preserves media SHA-256 fingerprints and analysis state in SQLite snapshots to avoid unnecessary re-analysis after restoring the database.
- Documents backup scope and limitations: original media is not copied and one-click restore is not yet available.

## [0.7.0] - 2026-12-29

- Added protected 18+ groups with owner/admin, selected-user, and group-password access policies.
- Added a global 18+ vault with optional password protection and per-session timed unlock; users without permission do not receive protected media records.
- Added file-level adult marking that persists independently of group membership; deleting a protected group or removing a file from it does not make the file public.
- Added automatic privacy hints for explicitly marked folders and configurable local AI classification; uncertain positive detections remain hidden for review.
- Added workload presets and independent controls for full-drive discovery, folder monitoring, new-folder registration, automatic AI analysis, automatic group creation, and group filling.
- Added throttled full-drive discovery with pause/resume/stop and a debounced filesystem watcher that tracks additions, changes, moves, and deletions.
- Fixed repeat scans so existing files receive newly enabled privacy/group policies without duplicate media records.
- Separated folder-group and semantic-group creation limits so one category does not exhaust the other.
- Added persistent per-user throttling for global and group 18+ password unlocks (five failed attempts trigger a 15-minute cooldown).
- Protected dashboard aggregates from exposing counts and storage size for hidden adult media to non-owner accounts.
- Made global AI group auto-fill a master switch while keeping per-generated-group opt-outs effective; automatic topic suggestions cannot create NSFW/18+ topic groups.
- Fixed unlock prompts when the global password is required while the visual privacy plate is disabled; owners are not prompted for group passwords they are authorized to bypass.

## [0.6.0] - 2026-12-29

- Added separate discovery, folder-monitoring, AI-analysis, group-generation and group-filling policies, with server, balanced, quiet, media-server and manual presets.
- Added full local-drive discovery with pause, resume, stop, progress counters and configurable throttling.
- Improved folder monitoring: newly-created folders can be registered as catalogs, file changes are debounced, deleted files are marked missing, and optional AI jobs are queued only when enabled.
- Added bounded automatic folder groups and reusable AI semantic groups; automatic group creation and filling can be controlled independently.
- Strengthened adult-media privacy: path markers are protected even for items indexed by earlier releases, uncertain positives stay hidden, group removal does not implicitly unhide media, and adult-group deletion preserves file-level privacy.
- Secured group mutation and population endpoints with administrator authorization.
- Added/expanded settings for adult classification, global shield, group access modes, user-level adult permission and workload tuning.

## [0.5.2] - 2026-12-29

- Added explicit React Router routes for every application section and compatibility redirects for `/calendar`, `/graph`, and `/chat`.
- Fixed stop controls so an active backend always accepts a shutdown signal; the supervisor performs graceful process-tree shutdown, with a delayed project-scoped fallback if the supervisor is unavailable.
- Service status now reports the currently responding backend and can discover the matching Vite preview process when PID metadata is stale.
- Added stop verification that checks both the API and frontend listener instead of treating any API error as proof of shutdown.
- Refined the visual system: consistent action-button geometry, polished cards and surfaces, custom checkboxes, switches and sliders, route/page motion, and improved mobile layouts.

## [0.5.1] - 2026-12-29
- Added direct URL routes for all application sections and animated route transitions.
- Reworked service shutdown so the supervisor owns and terminates the backend/frontend child processes after acknowledging the request.
- Restricted service shutdown/restart, LAN configuration, firewall and Explorer integration to administrator roles.
- Refined shared controls, responsive layouts, range sliders, checkboxes, switches and motion design.
## [0.5.0] - 2026-12-29

### Added
- Browser routes for every application section with direct links and refresh-safe navigation.
- Animated route transitions using Framer Motion.
- Unified control system for buttons, checkboxes, switches, selects, and range sliders.

### Fixed
- Background service stop/restart signaling is scheduled from the ASGI event-loop thread after the HTTP response is returned.
- Service status now exposes manager liveness and stop/restart state more reliably.


Notable changes are documented here. This project is pre-release; the changelog may be incomplete.

## 0.4.2 — 2026-12-29

- Added local owner bootstrap and multi-account authentication with owner/admin/viewer roles.
- Added short-lived access tokens, rotating refresh tokens, session listing/revocation, password changes, and account management.
- Added LAN client access configuration while keeping the backend API on loopback by default.
- Added compact responsive UI layouts and mobile navigation.
- Added background service controls and Windows Explorer integration management in the web admin.
- Added local storage paths for SQLite, Qdrant, and Kuzu.

## 0.3.x

- Expanded media cataloguing and processing pipeline, gallery, groups, calendar, hybrid search, graph view, model management, and Windows launch scripts.

## 0.1.x

- Initial FastAPI + React project foundation and local media library prototype.

## 0.8.0 — Localization, appearance and backups

- Added a typed, key-based locale dictionary (`frontend/src/i18n.tsx`) with Russian and English starter packs.
- Added validated JSON locale import. Custom translations are stored in browser-local preferences.
- Added dark/light/system appearance modes and a configurable accent color.
- Added scheduled and on-demand metadata/index backups with optional AES-256-GCM encryption.
- Backups include the SQLite database (users, settings, catalogs, media records, groups, permissions, jobs and fingerprints), graph/vector indexes and application settings. Original photos/videos are not copied.
- Existing SHA-256 fingerprints and analysis state are preserved in the database snapshot to avoid unnecessary re-analysis after restore.


## 0.9.0 — Durable indexing pipeline

- Added a persistent SQLite hashing queue independent from AI inference.
- Added streaming XXH3-128 + SHA-256 hashing and exact duplicate lookup.
- Added content fingerprints and hash status to media records.
- Discovery, watched folders, and manual file import now enqueue hashing first.
- Automatic AI analysis is queued only after successful hashing.
- Added hash worker lease recovery and queue status endpoint.
- AI jobs now record worker identity and heartbeat/lease timestamps.
- AI processor reuses stored SHA-256 instead of re-reading the file when possible.

## 0.10.0 — Advanced media pipeline

- Added adaptive resource governor using CPU, RAM and NVIDIA free VRAM signals.
- Added optional PySceneDetect scene-boundary extraction with bounded FFmpeg sampling fallback.
- Added perceptual image hashes and near-identical frame suppression.
- Added opt-in NudeNet evidence detector; adult decisions remain contextual and conservative.
- Added opt-in multilingual SigLIP image/text encoder, separate Qdrant visual collection, visual text-to-image search, and a durable backfill queue.
- Added retry backoff for AI jobs and controls to retry failed hash jobs.
- Added processing capability/resource telemetry and advanced processing controls in the admin UI.

[executed on device: ROSHKAM-PC (8158b889-95d4-46b5-9fb7-d67cca21929b)]