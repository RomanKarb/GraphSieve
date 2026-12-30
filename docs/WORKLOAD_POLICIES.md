# Workload policies and background automation

GraphSieve separates four independent concerns. A preset selects an initial combination, but it does not lock the controls.

## 1. Discovery: what the library knows about

**Full-drive discovery** is a one-shot, owner/admin-started traversal of available local drives. It is not a permanent watcher. It can be paused, resumed, or stopped. Each committed media record and counter remains saved. Fixed drives are scanned; removable drives are included only when the corresponding setting is enabled. System, recycle-bin, application, development, and runtime directories are skipped.

**Connected catalogs** are explicit roots selected by the user. Each catalog can be recursively scanned and can have its own watcher flag.

## 2. Monitoring: how changes are noticed

`monitor_folders` enables a watchdog observer for catalog roots whose `watch` flag is enabled. File events are debounced by `monitor_debounce_seconds`; writes are given time to settle before they are read. File additions and modifications are reconciled by path, size, and modification time. Deletions and moves mark old paths as missing. A moved directory is re-walked as a bounded subtree so its existing media is not lost even when automatic catalog registration is disabled.

`auto_discover_folders` decides whether newly created subfolders under watched roots also become catalog records. It is independent from watching file events. Automatic catalog creation has a safety cap; files are still indexed by the watched root when the cap is reached.

## 3. AI analysis: when expensive work runs

`auto_ai_analysis` queues Vision/OCR/embedding/Whisper work for newly discovered or changed media. The processor uses a persisted queue and a configurable concurrency limit; the default is one AI job at a time. Full scanning and filesystem monitoring can continue with AI disabled, creating metadata-only pending records. The user can later start analysis for pending items from Settings or the Processing page.

Long model calls are not forcibly interrupted in the middle. Pause and stop take effect at safe task boundaries.

## 4. Groups: how organization is maintained

`auto_create_groups` permits bounded folder collections during discovery and reusable semantic groups during AI processing. AI group generation proposes a small number of reusable topics per analyzed item and avoids creating an adult group; adult privacy is evaluated separately.

`auto_fill_groups` controls automatic membership. Folder groups are keyed by normalized absolute folder path, while semantic groups use descriptions/rules and vector similarity. A media record can belong to multiple groups. Folder and semantic generated-group limits are independent. The per-group `auto_enabled` flag can opt a folder/rule group out of automatic filling. The global `auto_fill_groups` setting is a master switch; changing it synchronizes AI-generated semantic groups, after which an individual generated group can be opted out until the global setting is changed again.

## Presets

| Preset | Monitoring | New folders | Auto AI | Auto create groups | Auto fill | Typical use |
|---|---:|---:|---:|---:|---:|---|
| `server_full` | On | On | On | On | On | Dedicated server with spare CPU/GPU and storage. |
| `balanced` | On | On | On | On | On | Main PC; sequential AI with lower background throughput. |
| `quiet` | On | On | Off | Off | Off | Low-impact indexing; analyze when convenient. |
| `media_server` | On | Off | Off | Off | Off | Serve an existing library with minimal background work. |
| `manual` | Off | Off | Off | Off | Off | Fully manual catalog scans and AI queue starts. |

After selecting a preset, review each independent setting and choose only what the machine should do. `discovery_throttle_ms` controls delay during scans; `monitor_debounce_seconds` coalesces bursts of file events; `low_resource_mode` inserts additional idle time between AI jobs. These are throttling controls, not a guarantee of zero CPU/GPU use.

## Recommended operational flow

1. Add one or more known media roots in Catalogs.
2. Select a workload preset.
3. Enable folder monitoring only for roots that should remain watched.
4. Enable new-folder registration if the library structure changes often.
5. Enable AI automation only when the machine can process new items continuously; otherwise use quiet/media-server and start pending analysis manually.
6. Use full-drive discovery as a deliberate one-time operation, preferably when the machine is idle.

The application never edits or relocates source media. Removing an indexed file from disk marks it missing; it does not delete the original file or automatically erase the historical record.


## Compute device policy (CUDA)

- `cpu`: run supported inference on CPU only.
- `gpu`: require a working NVIDIA CUDA runtime for PyTorch-backed SigLIP; if CUDA or free VRAM is unavailable, fail visibly instead of silently reporting a CPU fallback. Faster-Whisper/WhisperX likewise do not silently fall back after a CUDA model-load failure.
- `balanced`: prefer CUDA when the runtime is available and the configured VRAM reserve is satisfied; otherwise use CPU for workloads that support fallback.
- Selecting GPU or Balanced in Settings asks for confirmation, then installs the official CUDA-enabled PyTorch wheel into the project virtual environment using the PyTorch `cu126` index. Restart the application after installation.
- Ollama manages its own GPU offload and must be checked independently. SigLIP must also be enabled to produce visual vectors. whisper.cpp is currently a CPU build. CUDA Whisper requires a CUDA-enabled CTranslate2 build plus compatible CUDA/cuDNN runtime libraries; this is reported separately.
- SHA-256/XXH3 and perceptual hashing remain CPU work. File hashing is streaming I/O + cryptographic hashing; pHash includes image decoding and is not accelerated by this PyTorch setup. GPU transfer overhead would not reliably improve these stages.


## OCR performance tiers

OCR is not a full-resolution operation on every image. Every image first uses a
1280 px / 1.6 MP screening raster and a detector-only pass. Files without a
substantial text footprint are marked as OCR-skipped; the high-resolution
source is not opened and the recognizer is not initialized for those files.

The setting `ocr_profile` supports `auto`, `fast`, `balanced`, and `maximum`.
`auto` derives its value from the established workload preset:
- `balanced` workload -> Balanced OCR.
- `server_full` workload -> Maximum OCR.
- `quiet`, `media_server`, and `manual` -> Fast OCR.

Fast recognizes only the screening raster and does not run recovery passes.
Balanced opens likely documents at up to 3072 px (up to 4096 px for narrow
tickets) and 6 MP, with one normal pass. CLAHE/adaptive thresholding and
merged-fragment recovery are enabled only when the document result is low
confidence; Balanced does not run morphology or Tesseract. Maximum uses up to
4096 px / 8 MP, both targeted preprocessing variants, merged recognition
recovery, and Tesseract only after a poor RapidOCR result.

RapidOCR v3 uses `onnxruntime-gpu==1.20.1` with
`CUDAExecutionProvider(device_id=0)` when `compute_device_mode` is `gpu`,
`balanced`, or `auto`, and when enough VRAM is available. `gpu` is strict:
the OCR stage reports an error if CUDA is unavailable or the active detector/
recognizer session does not prioritize `CUDAExecutionProvider`. `balanced`
and `auto` use CPU when the provider is unavailable, the configured VRAM
reserve is not met, or CUDA session activation fails. CPU inference is bounded
to 2 intra-op and 1 inter-op ONNX Runtime threads; OpenCV is limited to 2
threads. In `gpu` and `balanced` compute modes, missing CUDA or insufficient
free VRAM is an explicit OCR error rather than a silent CPU inference fallback.
Only `auto` may fall back to CPU. Image decode, resize, box postprocessing,
and other non-ONNX stages remain CPU operations.
