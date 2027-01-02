# Processing pipeline

## Ordered catalog-wide stages

The AI queue is a catalog-wide staged pipeline. It does not finish all nine stages for one file while the remaining files are still at stage 1. Stages 1–7 are durable per-file work, stage 8 is the separate global face worker, and stage 9 is one catalog-wide album pass.

1. **Metadata** — media metadata, capture date, dimensions, GPS and catalog context.
2. **Local preparation** — image and video thumbnails; audio analysis and video speech transcription when the configured Whisper engine is enabled.
3. **OCR and face regions** — OCR for images or extracted video frames, plus optional YuNet face detection, five-landmark alignment and durable face crops.
4. **Ollama Vision** — visual descriptions and the final media summary.
5. **Events and local relationships** — date-derived events and configured folder membership. This stage does not create thematic AI groups or smart albums.
6. **Semantic index** — Ollama embeddings and Qdrant upsert.
7. **Knowledge graph** — Kùzu media, event, location, person, folder and other extracted-evidence relationships.
8. **Global face clustering** — the separate YuNet/AdaFace face worker builds 512D embeddings, performs local HDBSCAN/cosine matching, resolves person profiles and refreshes Kùzu person edges and Qdrant person payloads. Stage 8 has no Ollama/VLM inference.
9. **Smart albums** — archive-wide vector macro-clustering, compact evidence dossiers, Ollama naming/semantic merging, and batched SQLite + Kùzu album membership writes.

The hash queue remains a separate prerequisite and is drained before the AI stage queue starts. Discovery and hashing do not count as successful AI stages.

## Hard stage barriers

A catalog may advance from per-file stage N to stage N+1 only after every queued media job in the selected catalog scope has a durable `completed` or permitted `skipped` record for stage N. Each successful per-file stage is committed and saved as `resume:N+1`; the worker then selects only files belonging to the catalog's earliest unfinished stage.

Stage 8 starts only after the stage-1–7 catalog barrier has drained. It consumes only media with a durable successful stage-7 graph record. Stage 9 cannot start until every eligible stage-8 face job in every selected catalog scope has reached a terminal state and the face/person links have been synchronized to Kùzu. When face recognition is explicitly disabled, stage 8 is a verified skip and stage 9 may proceed.

A failure is not a successful skip. If an enabled/required module is missing, returns an error, produces an empty mandatory result, or its target index is unavailable, the current file fails that stage. The worker retries that same stage up to its retry limit. Once retries are exhausted, the catalog is blocked at that stage: no file can begin a later per-file stage until the error is corrected and the failed stage is retried.

Examples:
- OCR disabled explicitly in analysis settings: stage 3 may record OCR as `skipped`.
- OCR enabled but Tesseract disabled, missing, or failing: stage 3 fails and blocks stage 4.
- Face detection enabled but YuNet model loading, image decoding or frame detection fails: stage 3 fails. The stage does not silently fall back to Haar cascades.
- Ollama Vision returns an empty result: stage 4 fails.
- Embeddings enabled/required but Ollama embedding or Qdrant is unavailable: stage 6 fails.
- Kùzu is unavailable or rejects a graph write: stage 7 fails.
- A stage-9 Ollama/SQLite/Kùzu failure is recorded in `archive_grouping_states`; the already-built vectors and face profiles remain intact. The final album stage can be retried without repeating stages 1–8.

A stage is skipped only for an explicitly disabled optional function or a media-type-inapplicable operation. A genuine error is never rewritten as a skip or success.

## Stage 9: large-archive smart albums

The album worker runs only after stages 1–8 are complete for the selected scope. It loads the already-computed text embeddings from Qdrant in bounded batches (up to 500 points) into a normalized NumPy matrix. It never re-embeds the media and never builds an N×N pairwise-similarity matrix.

The macro-clustering pass uses bounded-memory spherical cosine k-means with at most 45 coarse clusters. The minimum core size is `max(15, int(total_vectors * 0.005))`; for 16,000 vectors this is 80. Buckets smaller than the minimum are treated as tails/noise. A tail file is attached to the nearest surviving centroid only when cosine similarity is at least 0.72; otherwise it stays outside smart albums in the general gallery. The similarity work is O(N×K) with a small K (at most 45), not O(N²).

For each macro-cluster, GraphSieve creates a compact dossier using Qdrant vectors, SQL metadata/text and existing Kùzu edges (`APPEARS_IN`, `IN_EVENT`, `ABOUT`, `AT_LOCATION`, `AT_PLACE`). It contains 3–5 central medoids, its dominant year/season, frequent OCR and Whisper terms, recognized people/events/topics, the share of files with clustered/recognized faces, and common cities/GPS cells. Ollama names each batch of dossiers in Russian (1–3 words). A final Ollama merge pass consolidates clusters with the same clear theme (for example, multiple screenshot or landscape clusters) and avoids protected user albums.

The final album rows are stored as ordinary Groups for compatibility with the collection UI. Auto-managed membership rows use `GroupFile.source = "ai_album"`. Kùzu stores explicit `AlbumNode` nodes and `BELONGS_TO_ALBUM` edges; existing `GroupNode/IN_GROUP` links remain available for compatibility. SQL membership inserts/deletes and Kùzu relationship writes are chunked to at most 500 records per transaction.

The album revision state is durable and idempotent. A crash during generation leaves the same revision resumable; retries reuse deterministic album identities and do not create duplicates. Only AI-owned memberships are replaced. Legacy generated groups are protected during migration because their previous edit history cannot be reconstructed. New user-renamed, manually edited, manually populated, or pinned albums are protected from future automatic replacement. The processing dashboard exposes the final stage's queue, status, progress, group count and cluster count.

## Resume and crash recovery

Each per-file stage boundary is saved in SQLite. A worker restart resumes from the first stage without a verified completed/skipped record. A resume marker cannot bypass an earlier missing, failed, pending, processing, or unverified stage record.

A retry resumes the exact failed per-file stage, not stage 1. Successful completion resets the retry counter for the next stage. A failed stage blocks only the selected catalog scope; other independent catalogs can still be processed when selected separately.

The existing stage-summary and restart controls use the durable per-file stage journal. Restarting from stages 1–8 requeues the necessary files without discarding already verified earlier-stage results. Restarting stage 9 only sets the album-revision force flag; it does not rerun per-file analysis or face recognition.

## Face recognition stage 8

Face detection is recorded during stage 3. AdaFace IR-101 embedding extraction (512D) and global people grouping run in a separate durable supplemental queue (stage 8), consuming only face rows with status detected. This stage uses local PyTorch inference, HDBSCAN and deterministic cosine/centroid matching; it makes no Ollama or VLM requests. The queue also has a file-level backfill journal for existing media and video key frames. It does not replace or reorder the catalog-wide hard barrier across stages 1–7.

The stage-8 worker writes a 512-dimensional normalized AdaFace feature, compares it with profile centroids, and commits a clustered status only after a profile assignment. Its errors remain isolated from already completed stage-3 OCR/face evidence. Details, thresholds, quality rules and model checksums are documented in FACES.md.

## Resource policy

Hashing is streaming and uses bounded chunks; it does not load complete files into memory. The first three local stages can continue when GPU VRAM is low; GPU pressure must not prevent metadata, thumbnail, or CPU OCR work. Ollama-backed stages (stage-4 Vision and the final stage-9 naming/merge pass) consult the resource governor before starting another heavy inference. Stage 8 uses its own local PyTorch AdaFace runtime and never acquires an Ollama model lease. GPU inference remains serialized by the relevant runtime locks.

Ollama manages its own GPU offload and model retention. The catalog barrier ensures Vision cannot start until every file has reached a verified stage-3 result. The stage-4 Ollama lease is released before stage 8 begins; stage 9 acquires its lease only after the face queue is drained. A missing Ollama model therefore cannot block local face detection and matching.

## Discovery, hashing and optional workers

1. **Discovery** walks connected catalogs or filesystem watcher events. It writes paths, sizes, mtimes and folder/group relationships to SQLite. It does not invoke Ollama, Whisper, Vision or embeddings.
2. **Hash queue** (`hash_jobs`) computes XXH3-128 when `xxhash` is installed (BLAKE2b-128 fallback) and SHA-256 in one streaming pass. It stores a content fingerprint and exact duplicate relation.
3. **AI queue** (`jobs`) is independent. Auto-analysis jobs are enqueued only after hashing succeeds. Manual queue requests set `queue_ai` so hashing still precedes inference.
4. **Perceptual hash** is part of the lightweight hash stage when enabled. Existing hashed photos can be backfilled through a `perceptual_only` job without re-reading them for SHA-256 or running AI.
5. **Optional NudeNet queue** (`nude_detection_jobs`) independently checks images and selected video frames. It can backfill existing media without repeating Ollama Vision or Whisper; detector-only positives are marked suspected for review.
6. **Optional SigLIP queue** (`visual_embedding_jobs`) builds a separate Qdrant image/video visual index. It uses selected video scene frames and does not repeat the general AI pipeline.

### NSFW / 18+ evidence fusion

NudeNet and Stage-4 Ollama Vision are independent voters. Stage 4 persists its raw `adult_content` flag, confidence and reason in `source_metadata.adult_ai_vote`; a low-confidence positive by itself remains below the 18+ threshold, so ordinary photos are not promoted on one weak model guess. A high-confidence Stage-4 positive can classify a file on its own. A meaningful NudeNet result can classify it on its own, and a medium NudeNet result (score ≥20) corroborated by a positive Stage-4 vote with confidence ≥0.60 is retained as `suspected`. During migration, older Stage-4 votes are recovered from the saved raw Ollama response when the structured evidence field is absent.

The final writer combines these signals instead of allowing the last worker to overwrite the previous worker's decision. Stage 4 cannot clear a positive NudeNet result, and the NudeNet worker cannot clear a high-confidence Stage-4 positive. Manual review and folder/group protection take priority over automatic classification.

When enabled, the dedicated Ollama NSFW review now checks every NudeNet score ≥20, including scores above 75. A high-confidence safe category can still suppress a detector false positive; a weak/uncertain Ollama answer does not dilute a strong NudeNet result. The scoring revision is part of the durable job fingerprint, and startup queues stale fingerprints once so existing media is re-evaluated without rerunning the full AI pipeline, Whisper or face processing.

Hash jobs and AI jobs are SQLite rows. A worker records an owner, heartbeat and lease. At startup, abandoned `processing` rows are returned to their waiting state. Hashing retries transient failures up to three times. No source media is renamed, moved or deleted.

## Duplicate semantics

XXH3 is a fast prefilter, not a cryptographic identity. SHA-256 confirms exact byte equality. Perceptual similarity is deliberately separate and must never be treated as proof that two files are identical.

## SQLite deployment note

Use a local filesystem for the live SQLite database. SQLite WAL is not intended for concurrent multi-host access over a network share. For a multi-node deployment, move the metadata/queue database to a server database rather than sharing a SQLite file.
