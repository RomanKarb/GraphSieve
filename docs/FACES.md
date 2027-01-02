# Local face detection, embeddings and clustering

GraphSieve processes face images locally. Original media, aligned crops and biometric embeddings are not sent to a remote recognition API. Optional ambiguity arbitration uses the configured local Ollama/VLM service and sends only selected face crops to that local endpoint.

## Early detection — YuNet only

YuNet (`FaceDetectorYN`, OpenCV Zoo `face_detection_yunet_2023mar.onnx`) is the only face model used by early detection. It records the bounding box, confidence score and all five landmarks (eyes, nose tip, mouth corners). The detector candidate floor is `score >= 0.50` and `16×16` pixels; the old `0.78 / 48×48` rejection at detection time is intentionally removed so distant faces and difficult profiles can reach AdaFace. No identity embedding, Person profile or clustering is produced during detection.

The detector version is `yunet-2023mar-softfaces-v2`. Every accepted face is transformed using **all five** absolute YuNet landmarks with `cv2.estimateAffinePartial2D` into the canonical ArcFace/AdaFace 112×112 frame:

```python
[
    [38.2946, 51.6963], [73.5318, 51.5014],
    [56.0252, 71.7366], [41.5493, 92.3655],
    [70.7299, 92.2041],
]
```

The transform is applied with `cv2.warpAffine`. If a five-point affine transform cannot be computed, the detection is rejected; there is deliberately no bbox-square or three-point fallback. The aligned BGR crop is saved as a JPEG under `data/faces/aligned/` and persisted in `face_regions.aligned_crop` as a BLOB with the source bbox, score, landmarks and metadata. Stage 8 therefore vectorizes the cached 112×112 crop without reopening the original photo or decoding the video again. A contextual thumbnail remains available for the UI.

Video detection reuses the bounded scene/key-frame extractor and stores frame timestamps in seconds. A distinct observation is identified by `(media_id, frame_time_ms)`; a still image uses a null timestamp. Existing `ignored_faces` boxes continue to be filtered by media, timestamp (±250 ms) and IoU > 0.5. YuNet failures remain isolated file errors.

## Stage 4 — independent Ollama Vision face audit

The local Vision model may return `vision_face_present`, `vision_face_count` and `vision_face_confidence` alongside the ordinary media description. These values are normalized and stored under `source_metadata.vision_face_audit`; the normal media API exposes that audit object as `vision_face_audit`. For still images, the audit records YuNet's persisted detector count and the difference between the two estimates. A mismatch sets `review_recommended=true` only when Vision confidence is at least 0.65.

This is an advisory cross-check, not ground truth. Ollama never overwrites `MediaFile.face_count`, does not create embeddings, and does not directly delete or merge regions. An omitted audit is stored as unavailable rather than incorrectly interpreted as zero faces. Video frame counts are not compared to the number of unique detections because one person can appear in many sampled frames.

## Stage 8 — HF AdaFace IR-101 WebFace12M

The embedding model is **AdaFace IR-101 trained on WebFace12M**, with 512D output. GraphSieve uses the author's Hugging Face backbone file, not the 1.53 GB training `.ckpt`:

| Property | Value |
| --- | --- |
| HF repository | `minchul/cvlface_adaface_ir101_webface12m` |
| Pinned revision | `027f6149a89100a21e599d38a5010c24968120be` |
| File | `model.safetensors` (stored locally as `adaface_ir101_webface12m.safetensors`) |
| Published size | 260,980,552 bytes (261 MB) |
| SHA-256 | `2ea535a43877bd3de8091903935c783ce335be66a9f8917fae9a7a18ae4bbf56` |
| Output | 512D float32, L2 normalized |
| Input | RGB, 112×112, mean/std 0.5 |

The installer streams the pinned file in chunks to a temporary `.part` file, exposes download progress, calculates SHA-256 while writing, and atomically renames it only after the checksum is correct. The checksum is checked again on demand from Settings → Modules. PyTorch/safetensors are never asked to load an unverified checkpoint.

Only the backbone is instantiated locally using the compatible CVLFace IR-101 iResNet definition. The safetensors reader maps the nested `model.net.*` backbone keys and validates the complete expected backbone state. No training classifier head, 600k-class identity head, optimizer or scheduler state is loaded. Remote code execution is not enabled.

### PyTorch device and preprocessing

Before first inference, GraphSieve's module manager prepares the compatible PyTorch runtime: NVIDIA CUDA when available, otherwise CPU. YuNet detection does not import PyTorch or initialize CUDA. The runtime exposes its active backend as `PyTorch CUDA` or `PyTorch CPU`.

The persistent aligned crop is stored as OpenCV BGR. It is converted once to RGB for this specific HF checkpoint and normalized as:

```python
tensor = ((tensor / 255.0) - 0.5) / 0.5
```

The model runs in `eval()` and `torch.inference_mode()`. For each aligned crop, the original and a horizontal flip are passed through the model; the two 512D features are summed and L2-normalized. Default batch sizes are 32 on CUDA and 8 on CPU. When CUDA memory is insufficient, the batch is retried at progressively smaller sizes before falling back to CPU FP32.

### Two-stage people clustering — Core Clusters → Soft Assignment

Stage 8 no longer runs HDBSCAN over every face embedding.

**8.1 — Core Clusters.** Only faces with `score >= 0.75`, source bounding box at least `48×48` pixels and no strong-profile landmark signal may seed a person cluster. A conservative yaw proxy checks normalized horizontal displacement of the nose from the midpoint between the eyes; strong profile observations are held for the second pass. HDBSCAN runs only on these core embeddings. Its candidate clusters are post-checked with a complete-link cosine guard: every pair inside a final core must have cosine similarity `>= 0.52`, so a transitive similarity chain cannot pull unrelated people into one group. An unavailable HDBSCAN installation falls back to average-linkage clustering or a deterministic complete-link grouping.

For each resulting person, GraphSieve creates a frozen 512D centroid from the arithmetic mean of that person's eligible core embeddings, followed by L2 normalization. Existing user-confirmed/renamed profiles remain protected anchors.

**8.1b — Conservative second-pass core reconciliation.** After the first-pass groups have been formed, the worker compares automatic profiles using only their best core exemplars. It uses median cross-profile cosine linkage, a higher threshold for singleton-to-singleton links (`0.60`; `0.57` when either side has multiple core exemplars), a lower-quartile guard for larger comparisons, and reciprocal nearest-neighbour agreement with a `0.035` uniqueness margin. It merges one best pair at a time and recomputes the target centroid before the next comparison. This is inspired by the two-pass gallery-building approach Apple has publicly described, but is an independent GraphSieve implementation, not Apple's proprietary algorithm. It specifically lets duplicate singleton profiles converge without allowing weak crops to merge identities.

**8.2 — Soft Assignment.** Every non-core observation (small face, confidence below `0.75`, or strong profile) is compared independently with the frozen core centroids. It is attached only when the best cosine similarity is `>= 0.44` and exceeds the second-best centroid by at least `0.06`. Soft observations are never clustered against each other and never participate in the core centroid used during the current run. If no unambiguous core match exists, a usable observation receives its own one-observation profile in «Одиночные лица (прохожие)».

**Identity-quality quarantine.** Embeddings from unusable crops are not promoted to people and cannot influence clustering. Crops are placed in the separate «Плохого качества» review section only when the face is extremely small (`<18px`), very small and strongly blurred (`<28px` with sharpness `<5`), simultaneously tiny/low-confidence, or severely blurred (`<64px` with sharpness `<2.5`). A small or borderline face that still has identity information is not discarded: degraded soft candidates must pass a stricter core match (`>=0.50` with a `0.08` second-place margin), while ordinary soft candidates retain the `0.44 / 0.06` rule. User-verified observations are never automatically quarantined. Poor-quality observations remain stored and can be inspected; they are not silently deleted.

Neither core-profile consolidation nor soft assignment uses capture date as an identity cutoff. A face from 2016 remains eligible to match a face from 2026. Capture time is used only as media metadata and to distinguish separate video-frame observations; temporary clothing/body context is not treated as a decade-spanning identity signal. Later singleton reconciliation and VLM pair arbitration use core-only centroids, preventing soft observations from indirectly pulling two people together.

Because earlier detector versions discarded sub-48px / sub-0.78 detections before saving them, newly discoverable distant faces require a face rescan after this update (`POST /api/faces/rescan`); they cannot be reconstructed from old aligned crops.

### Checkpoint-versioned vector cache

Every region stores the 512D vector, `feature_dim=512` and the model version `adaface-ir101-webface12m-hf-027f6149`. A 512D vector from another checkpoint is still stale and must not enter the current global clustering run. Startup migrations invalidate old/mismatched vectors and associated centroids, while preserving profile IDs, names, manual-name flags, verified regions and ignored-face decisions. Re-embedding reads the cached aligned crop, not the original media.

The worker globally re-clusters every valid vector for the current model version, not just the current worker batch. It uses HDBSCAN (`min_cluster_size=2`, `min_samples=1`) when installed, otherwise average-linkage agglomerative clustering with cosine distance. If neither clustering package is present, a conservative deterministic cosine fallback is used. HDBSCAN noise is retained as individual observations rather than discarded. Automatic profile IDs are reused by maximum membership overlap so a rerun does not arbitrarily churn profile IDs.

## User-confirmed anchors and VLM

Renaming a profile sets `manual_name=true`; confirming a face sets `is_verified=true`. These profiles/regions are immutable clustering anchors: a global rebuild does not move or rename them. New observations can join an anchor only above the conservative similarity threshold with a clear best-match margin. Persisted identity centroids are the L2-normalized arithmetic mean of core-quality embeddings (plus explicitly user-verified anchors); soft-assigned observations never reshape the identity reference. Moving or merging faces remains an explicit user action.

For ambiguous candidates, the local Ollama/VLM review runs after vectorization and clustering when a local Vision model is configured. The face-validity pass reviews every new unverified detection in batches of up to eight, including soft-only/singleton profiles without a core centroid. It receives the unwarped context crop first so it can distinguish a real face from a body fragment that may look misleading after alignment. Only a confident negative result (confidence >= 0.85) is quarantined; missing, malformed or timed-out VLM responses leave the deterministic detection unchanged.

The pair-arbitration pass also shortlists usable soft-only profiles with temporary AdaFace probe vectors. These vectors never modify a saved identity centroid and never trigger a merge by cosine similarity alone. The local VLM must confirm that every compared crop is a real human face and that both profiles depict the same person with confidence >= 0.88 when a soft probe is involved. Core-only comparisons retain their existing threshold. A crop is quarantined from pair feedback only when its separate `valid_human_face_confidence` is >= 0.85; absent, malformed or low-confidence per-crop feedback blocks a merge but does not remove the region. A merge also requires a confident positive face check (>= 0.85) for every compared crop. User-confirmed profiles and manually named profiles are excluded from automatic VLM pair candidates.

## «Одиночные лица (прохожие)»

A cluster is shown in this category only while it contains exactly one unique observation in the entire media library. For a photo the observation is the one image; for a video it is a particular key-frame timestamp. Multiple detections of the same person in separate video frames count as multiple appearances. When a new frame joins the cluster, its unique-frame count is recomputed and the profile is promoted to the main people list automatically.

The persisted `is_single_passerby` flag is maintained on profiles and regions; the older `is_single` field remains for compatibility.

## Idempotence, progress and recovery

Stage 8 stores each feature on its face region and skips it only when both the 512D shape and the exact model-version tag match. Stale vectors are re-embedded from the cached aligned crop. Crop/feature writes, profile assignments and centroid refreshes are committed in bounded transactions. Per-file failures do not abort the rest of the archive.

The UI exposes four worker phases: PyTorch vectorization, global clustering, local VLM arbitration and profile assembly. A stage-8 failure does not rewrite a successful YuNet detection checkpoint. The worker continues to respect the stage-7 readiness barrier.

## Model lifecycle and offline CI

Importing detection or worker modules does not download weights or initialize PyTorch/CUDA. The explicit `POST /api/faces/models/download` installs the small YuNet detector, the managed safetensors reader and the pinned AdaFace backbone. The `POST /api/faces/models/verify` endpoint forces an on-disk SHA-256 re-check. Automatic downloads fail closed when `CI=true`; CI tests do not require model files. A runtime without PyTorch can still perform YuNet detection and store aligned crops; stage 8 reports an isolated dependency/runtime error rather than pretending recognition succeeded.

## SQLite schema and compatibility

Startup migrations add:
- `face_regions.aligned_crop` (112×112 JPEG BLOB);
- `face_regions.feature_dim` (512 for AdaFace);
- `face_regions.feature_model` (exact checkpoint tag);
- `face_regions.is_single_passerby`;
- `face_profiles.is_single_passerby`.

Migrations clear vectors created by other model versions and invalidate their centroids. They preserve profile IDs, manual names, verification flags, source media and the ignore list. No source media is deleted.

## API surface

- `GET /api/faces` — main people profiles, «Одиночные лица (прохожие)» and the separate «Плохого качества» review section.
- `GET /api/faces/models`, `POST /api/faces/models/download`, `POST /api/faces/models/verify` — model status, installation and explicit checksum verification.
- `GET /api/faces/profiles/{id}/regions?after=0&limit=48&view=faces|media` — paginated face or media view.
- `PATCH /api/faces/profiles/{id}` — persistent rename/anchor.
- `POST /api/faces/profiles/{id}/verify`, `POST /api/faces/regions/move`, `POST /api/faces/profiles/merge`, `POST /api/faces/regions/ignore` — feedback actions.
- `POST /api/faces/re-evaluate`, `POST /api/faces/rescan`, `POST /api/faces/retry-errors` — maintenance actions.
- `GET /api/faces/worker/status` — worker phase and queue state.

Mutations require an administrator role. Profile and media responses continue to pass through the existing protected-media visibility checks.
