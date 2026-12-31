# Advanced media pipeline

GraphSieve keeps the default installation lightweight. Advanced detectors are opt-in and never modify source media.

## Pipeline

1. Discovery records path, size, mtime and metadata in SQLite.
2. The persistent hash worker streams each file once through XXH3-128 (or BLAKE2b fallback) and SHA-256. It checks the file did not change during the read and records an exact-duplicate relationship.
3. The AI worker processes one media item at a time. It uses Ollama for descriptions and text embeddings, Faster-Whisper for speech, and FFmpeg for video frames.
4. Video analysis prefers PySceneDetect scene boundaries, then samples bounded frames across the full duration. Perceptually redundant frames are removed when ImageHash is installed.
5. Image perceptual hashes are part of the lightweight hash stage. Existing files can be backfilled from the duplicate-review page without rerunning AI analysis.
6. Optional NudeNet runs in its own durable queue after lightweight hashing. It can backfill existing photos and videos without rerunning Ollama Vision or Whisper. Detector-only positives are marked suspected and hidden for review, never treated as a definitive verdict.
7. Optional SigLIP has a separate persistent `visual_embedding_jobs` queue and a separate Qdrant collection. It encodes images directly and represents videos with a normalized average of selected scene-frame embeddings. Rebuilding the visual index does not repeat Ollama Vision or Whisper.
8. Similar-photo search combines SigLIP cosine neighbours, SFace face vectors, pHash+dHash distances and same-folder capture-time proximity. A time window of up to three minutes only labels a candidate as a burst/series when its SigLIP similarity is at least 0.80; time alone never makes a photo a duplicate.
9. New perceptual signatures store two 64-bit hashes (pHash + dHash) after `ImageOps.exif_transpose`. Existing 64-bit pHash rows remain readable and are queued for dHash backfill by **Build pHash + dHash** / the missing-hash rebuild.
10. The hybrid endpoint is available at `/api/similar` and `/api/duplicates/visual`. Its sensitivity parameter controls both the visual cosine threshold and the accepted Hamming distance. Exact SHA-256 duplicates remain a separate category and are never auto-deleted.
11. The duplicates review endpoint accepts independent `include_sha256`, `include_phash` and `include_series` flags plus a 0–100 sensitivity value. pHash/dHash groups are generated with bounded locality-sensitive hash buckets and exact Hamming rechecks; the candidate-pair budget prevents quadratic work from unbounded archives. Series groups use same-folder EXIF/file timestamps (maximum three minutes) and require a SigLIP cosine match.
12. `POST /api/search/by-file` accepts multipart `file` plus `analyze_visual_ai`, `analyze_audio_ai`, `use_siglip`, `use_phash`, `sensitivity` and `limit`. Image and video descriptions reuse the existing non-thinking Ollama Vision service for scene, objects, tags and mood/atmosphere extraction; video contributes up to five scene/key frames. Audio/video transcription reuses the configured Whisper engine and serializes access with the main catalog worker. Embeddings are searched in the existing text Qdrant collection; visual vectors are searched in the SigLIP collection.
13. Uploaded samples are streamed into a request-scoped system temporary directory with a configured-size ceiling. They are never inserted into `media_files`, never enqueued for indexing, and the temporary directory is removed after the response (including error paths). Search result rows continue to pass through the normal hidden/adult-access checks.

## Optional dependencies

The regular `backend/requirements.txt` contains lightweight ImageHash and PySceneDetect packages. For advanced model features:

```powershell
.\backend\.venv\Scripts\python.exe -m pip install -r backend\requirements-advanced.txt
```

Install a PyTorch build compatible with the machine's CUDA driver separately from the official PyTorch selector. SigLIP is disabled by default; enable it in Settings, then use **Build / update visual index**. The first run may download model weights from Hugging Face. This is the only advanced feature here that may require an external model download.

NudeNet is disabled by default and owner-controlled. It may download its detector weights on first use. A positive detection is only evidence; lighting, skin exposure, medical and artistic imagery can produce false positives.

## Resource governor

The worker checks CPU, RAM and NVIDIA free VRAM before starting heavy work. When pressure is critical and `pause_heavy_on_pressure` is enabled, the worker waits and checks again. It does not kill a running model or interrupt an FFmpeg process mid-write. GPU inference remains serialized to avoid competing models on small GPUs.

## Recovery and idempotency

Hash, AI and SigLIP jobs are persisted in SQLite. A worker claims a job, records status and attempts, and retries transient failures with bounded backoff. On process startup, stale `processing` records are returned to their queues. Analysis fingerprints include content fingerprint and relevant model/feature settings; cached work is skipped when inputs have not changed.

## Safety

- Original media is read-only by default.
- Generated frames and thumbnails live under the configured data directory.
- No face recognition or identity inference is performed by these additions.
- Visual embeddings are stored separately from text embeddings because their vector dimensions and semantic spaces differ.
