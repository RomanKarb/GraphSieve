# Processing pipeline

## Stages

1. **Discovery** walks connected catalogs or filesystem watcher events. It writes paths, sizes, mtimes and folder/group relationships to SQLite. It does not invoke Ollama, Whisper, Vision or embeddings.
2. **Hash queue** (`hash_jobs`) computes XXH3-128 when `xxhash` is installed (BLAKE2b-128 fallback) and SHA-256 in one streaming pass. It stores a content fingerprint and exact duplicate relation.
3. **AI queue** (`jobs`) is independent. Auto-analysis jobs are enqueued only after hashing succeeds. Manual queue requests set `queue_ai` so hashing still precedes inference.
4. **AI worker** runs metadata, image/video, Whisper, text embeddings, groups and graph updates. It reuses stored SHA-256 and records an analysis fingerprint tied to content and the relevant model/task versions.
5. **Perceptual hash** is part of the lightweight hash stage when enabled. Existing hashed photos can be backfilled through a `perceptual_only` job without re-reading them for SHA-256 or running AI.
6. **Optional NudeNet queue** (`nude_detection_jobs`) independently checks images and selected video frames. It can backfill existing media without repeating Ollama Vision or Whisper; detector-only positives are marked suspected for review.
7. **Optional SigLIP queue** (`visual_embedding_jobs`) builds a separate Qdrant image/video visual index. It uses selected video scene frames and does not repeat the general AI pipeline.

## Crash recovery

Hash jobs and AI jobs are SQLite rows. A worker records an owner, heartbeat and lease. At startup, abandoned `processing` rows are returned to their waiting state. Hashing retries transient failures up to three times. No source media is renamed, moved or deleted.

## Duplicate semantics

XXH3 is a fast prefilter, not a cryptographic identity. SHA-256 confirms exact byte equality. Perceptual similarity is deliberately separate and must never be treated as proof that two files are identical.

## Resource policy

Hashing is streaming and uses bounded chunks; it does not load complete files into memory. Workers yield between files and consult the resource governor for CPU, RAM and NVIDIA free VRAM before heavy inference. GPU inference is serialized. The AI, NudeNet and SigLIP queues remain independent; their optional model packages are not loaded unless the corresponding feature is enabled.

## SQLite deployment note

Use a local filesystem for the live SQLite database. SQLite WAL is not intended for concurrent multi-host access over a network share. For a multi-node deployment, move the metadata/queue database to a server database rather than sharing a SQLite file.
