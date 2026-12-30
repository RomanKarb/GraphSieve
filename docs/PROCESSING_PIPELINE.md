# Processing pipeline

## Ordered catalog-wide stages

The AI queue is a catalog-wide staged pipeline. It does not finish all seven stages for one file while the remaining files are still at stage 1. Instead, it holds a durable barrier at each stage:

1. **Metadata** — media metadata, capture date, dimensions, GPS and catalog context.
2. **Local preparation** — image and video thumbnails; video speech transcription when the configured Whisper engine is enabled.
3. **OCR and face regions** — OCR for images or extracted video frames, plus optional YuNet face detection, five-landmark alignment and durable face crops.
4. **Ollama Vision** — visual descriptions and the final media summary.
5. **Grouping and events** — rule/folder/date relationships and optional Ollama-assisted topic groups.
6. **Semantic index** — Ollama embeddings and Qdrant upsert.
7. **Knowledge graph** — Kuzu media and group relationships.

The hash queue remains a separate prerequisite and is drained before the AI stage queue starts. Discovery and hashing do not count as successful AI stages.

## Hard stage barriers

A catalog may advance from stage N to stage N+1 only after every queued media job in the selected catalog scope has a durable `completed` or permitted `skipped` record for stage N. Each successful per-file stage is committed and saved as `resume:N+1`; the worker then selects only files belonging to the catalog's earliest unfinished stage.

A failure is not a successful skip. If an enabled/required module is missing, returns an error, produces an empty mandatory result, or its target index is unavailable, the current file fails that stage. The worker retries that same stage up to its retry limit. Once retries are exhausted, the catalog is blocked at that stage: no file can begin a later stage until the error is corrected and the failed stage is retried.

Examples:
- OCR disabled explicitly in analysis settings: stage 3 may record OCR as `skipped`.
- OCR enabled but Tesseract disabled, missing, or failing: stage 3 fails and blocks stage 4.
- Face detection enabled but YuNet model loading, image decoding or frame detection fails: stage 3 fails. The stage does not silently fall back to Haar cascades.
- Ollama Vision returns an empty result: stage 4 fails.
- Embeddings enabled/required but Ollama embedding or Qdrant is unavailable: stage 6 fails.
- Kuzu is unavailable or rejects a graph write: stage 7 fails.

A stage is skipped only for an explicitly disabled optional function or a media-type-inapplicable operation. A genuine error is never rewritten as a skip or success.

## Resume and crash recovery

Each stage boundary is saved in SQLite. A worker restart resumes from the first stage without a verified completed/skipped record. A resume marker cannot bypass an earlier missing, failed, pending, processing, or unverified stage record.

A retry resumes the exact failed stage, not stage 1. Successful completion resets the retry counter for the next stage. A failed stage blocks only the selected catalog scope; other independent catalogs can still be processed when selected separately.

The existing stage-summary and restart controls use the durable per-file stage journal. Restarting from a selected stage requeues the necessary files without discarding already verified earlier-stage results.

## Face recognition stage 8

Face detection is recorded during stage 3. SFace embedding extraction and global people grouping run in a separate durable supplemental queue (stage 8), consuming only face rows with status detected. The queue also has a file-level backfill journal for existing media and video key frames. It does not replace or reorder the catalog-wide hard barrier across stages 1–7.

The stage-8 worker writes a 128-dimensional normalized feature, compares it with profile centroids, and commits a clustered status only after a profile assignment. Its errors remain isolated from already completed stage-3 OCR/face evidence. Details, thresholds, feedback semantics and model checksums are documented in FACES.md.

## Resource policy

Hashing is streaming and uses bounded chunks; it does not load complete files into memory. The first three local stages can continue when GPU VRAM is low; GPU pressure must not prevent metadata, thumbnail, or CPU OCR work. Model-backed stages (Vision, AI grouping when enabled, and embeddings) consult the resource governor before starting another heavy inference. GPU inference remains serialized by the shared inference lock where used.

Ollama manages its own GPU offload and model retention. The catalog barrier ensures Vision cannot start until every file has reached a verified stage-3 result. Model availability is checked only when the catalog reaches a model-backed stage, so a missing Ollama model cannot prevent local preprocessing from finishing.

## Discovery, hashing and optional workers

1. **Discovery** walks connected catalogs or filesystem watcher events. It writes paths, sizes, mtimes and folder/group relationships to SQLite. It does not invoke Ollama, Whisper, Vision or embeddings.
2. **Hash queue** (`hash_jobs`) computes XXH3-128 when `xxhash` is installed (BLAKE2b-128 fallback) and SHA-256 in one streaming pass. It stores a content fingerprint and exact duplicate relation.
3. **AI queue** (`jobs`) is independent. Auto-analysis jobs are enqueued only after hashing succeeds. Manual queue requests set `queue_ai` so hashing still precedes inference.
4. **Perceptual hash** is part of the lightweight hash stage when enabled. Existing hashed photos can be backfilled through a `perceptual_only` job without re-reading them for SHA-256 or running AI.
5. **Optional NudeNet queue** (`nude_detection_jobs`) independently checks images and selected video frames. It can backfill existing media without repeating Ollama Vision or Whisper; detector-only positives are marked suspected for review.
6. **Optional SigLIP queue** (`visual_embedding_jobs`) builds a separate Qdrant image/video visual index. It uses selected video scene frames and does not repeat the general AI pipeline.

Hash jobs and AI jobs are SQLite rows. A worker records an owner, heartbeat and lease. At startup, abandoned `processing` rows are returned to their waiting state. Hashing retries transient failures up to three times. No source media is renamed, moved or deleted.

## Duplicate semantics

XXH3 is a fast prefilter, not a cryptographic identity. SHA-256 confirms exact byte equality. Perceptual similarity is deliberately separate and must never be treated as proof that two files are identical.

## SQLite deployment note

Use a local filesystem for the live SQLite database. SQLite WAL is not intended for concurrent multi-host access over a network share. For a multi-node deployment, move the metadata/queue database to a server database rather than sharing a SQLite file.
