# Local face detection, embeddings and clustering

GraphSieve processes face imagery locally. Source media, aligned crops and biometric embeddings are not sent to a remote recognition API. The optional ambiguity review uses the locally configured Ollama/VLM endpoint only; it receives selected local face crops for pairwise verification.

## Stage A — lightweight detection and crop cache

YuNet (`FaceDetectorYN`, OpenCV Zoo `face_detection_yunet_2023mar.onnx`) is the only face model used by early detection. It records the bounding box, confidence score and five facial landmarks. No identity embedding, Person profile or clustering is produced during detection.

Each accepted face is aligned from all five landmarks to the canonical 112×112 recognition frame. The BGR crop is saved as a high-quality JPEG under `data/faces/aligned/` and persisted in `face_regions.aligned_crop` as a BLOB with the detection metadata. Stage 8 can therefore vectorize the crop without reopening large original photos or decoding video again. A contextual thumbnail remains available for the people UI.

Video detection reuses the bounded scene/key-frame extractor and stores the frame timestamp in seconds. A distinct observation is identified by `(media_id, frame_time_ms)`; a still image uses a null timestamp. Existing `ignored_faces` boxes continue to be filtered by media, timestamp (±250 ms) and IoU > 0.5. YuNet failures remain isolated file errors.

## Stage 8 — PyTorch AdaFace and global identity graph

The recognition model is **AdaFace IR-101 trained on WebFace12M**, using the official IR-101 backbone layout and a 512-dimensional output. The checkpoint is downloaded lazily to `data/models/faces/adaface_ir101_webface12m.ckpt` only when stage 8 needs a new vector or the administrator explicitly installs the model. The pinned checkpoint revision and integrity values are:

| Property | Value |
| --- | --- |
| Source revision | `534fa44f9499437645bd18eee376e52fd60bd931` |
| Expected size | 1,526,801,999 bytes |
| SHA-256 | `0e7a3238d2a50f3fe3860782534928ac7cb2598977cf897f6869fd5ac2493fd0` |
| Embedding | 512D float32, L2 normalized |

Download uses a streaming `.part` file, checks exact byte length and SHA-256, then atomically renames the verified checkpoint. Before importing PyTorch, the stage uses GraphSieve's existing `pytorch_cuda` module manager: it verifies the current runtime, installs the compatible NVIDIA CUDA build when a GPU is available, and otherwise prepares the CPU build. PyTorch is imported only on demand, so YuNet detection stays lightweight. CUDA inference uses half precision; CPU fallback uses float32. If a CUDA batch does not fit, the stage retries with progressively smaller GPU batches and then falls back to CPU.

AdaFace input is the cached 112×112 BGR crop normalized to [-1, 1]. Each batch includes the original and a horizontal flip. Both features are calculated under `torch.no_grad()`, averaged and L2-normalized. Default batch sizes are 32 on CUDA and 8 on CPU; the CUDA runtime retries on CPU if VRAM is insufficient.

The worker globally re-clusters every valid 512D face vector in the current database, not just the current worker batch. It uses HDBSCAN (`min_cluster_size=2`, `min_samples=1`) when installed, otherwise average-linkage agglomerative clustering with cosine distance. If neither clustering package is present, a conservative deterministic cosine fallback is used. HDBSCAN noise is retained as individual observations rather than discarded. Automatic profile IDs are reused by maximum membership overlap so a rerun does not arbitrarily churn profile IDs.

### User-confirmed anchors

Renaming a profile sets `manual_name=true`; confirming a face sets `is_verified=true`. These profiles/regions are immutable clustering anchors: a global rebuild does not move or rename them. New observations can join an anchor only above the conservative similarity threshold with a clear best-match margin. Verified embeddings retain the existing 2.5× centroid weight. Moving or merging faces remains an explicit user action.

For ambiguous candidates, the existing local Ollama/VLM review is run after vectorization and clustering when a local Vision model is configured. It reviews selected high-quality crops and borderline profile pairs; a VLM timeout/error never destroys the deterministic embedding result. This arbitration is local to the configured Ollama endpoint.

## «Одиночные лица (прохожие)»

A cluster is shown in this category only while it contains exactly one unique observation frame in the entire media library. For a photo the observation is the one image; for a video it is a particular key frame timestamp. Multiple detections of the same person in separate frames of one video count as multiple observations. When a new frame joins the cluster, the centroid and unique-frame count are recomputed and the profile is promoted to the main people list automatically.

The persisted `is_single_passerby` flag is maintained on profiles and regions; the older `is_single` field remains for compatibility.

## Idempotence, progress and recovery

Stage 8 stores each feature on its face region and skips already valid 512D vectors. A malformed/legacy 128D feature is treated as stale and re-embedded from the cached aligned crop. Crop/feature writes, profile assignments and centroid refreshes are committed in bounded transactions. Per-file failures do not abort the rest of the archive.

The UI exposes four worker phases: PyTorch vectorization, global clustering, local VLM arbitration and profile assembly. A stage-8 failure does not rewrite a successful stage-3 detection checkpoint. The worker continues to respect the stage-7 readiness barrier.

## Model lifecycle and offline CI

Importing detection or worker modules does not download weights or initialize PyTorch/CUDA. The explicit `POST /api/faces/models/download` installs the small YuNet model and large AdaFace checkpoint. Automatic downloads fail closed when `CI=true`; CI tests do not require model files. A runtime without PyTorch can still perform YuNet detection and store aligned crops; stage 8 reports an isolated missing dependency rather than pretending recognition succeeded.

## SQLite schema and compatibility

Startup migrations are additive and preserve existing profile names, ownership and verification decisions. They add:
- `face_regions.aligned_crop` (112×112 JPEG BLOB);
- `face_regions.feature_dim` (512 for AdaFace);
- `face_regions.is_single_passerby`;
- `face_profiles.is_single_passerby`.

Old 128D SFace blobs are invalidated for re-vectorization while their profile assignment and verification flags are retained. The rescan action preserves manually named/verified profiles and the ignore list. Source media is never deleted.

## API surface

- `GET /api/faces` — main people profiles and the passerby section.
- `GET /api/faces/models`, `POST /api/faces/models/download` — detector/recognizer state and explicit model installation.
- `GET /api/faces/profiles/{id}/regions?after=0&limit=48&view=faces|media` — paginated face or media view.
- `PATCH /api/faces/profiles/{id}` — persistent rename/anchor.
- `POST /api/faces/profiles/{id}/verify`, `POST /api/faces/regions/move`, `POST /api/faces/profiles/merge`, `POST /api/faces/regions/ignore` — feedback actions.
- `POST /api/faces/re-evaluate`, `POST /api/faces/rescan`, `POST /api/faces/retry-errors` — maintenance actions.
- `GET /api/faces/worker/status` — worker phase and queue state.

Mutations require an administrator role. Profile and media responses continue to pass through the existing protected-media visibility checks.
