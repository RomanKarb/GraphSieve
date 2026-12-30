# Local face recognition

GraphSieve's face subsystem is local-first. It uses OpenCV's YuNet detector and SFace recognizer; it does not upload source images, crops or feature vectors to a remote recognition service.

## Two-pass processing

### Pass A — detection and alignment (AI stage 3)

- Still images are decoded with a Unicode-safe OpenCV path and a Pillow fallback.
- Videos reuse the bounded key-frame extractor (scene_frames, FFmpeg/PySceneDetect). Each detected region retains the frame timestamp in seconds.
- YuNet runs with confidence threshold 0.78 and a minimum 48 × 48 face box. Five landmarks are passed to FaceRecognizerSF.alignCrop.
- A square contextual thumbnail is written to data/thumbnails/faces/; the aligned recognition crop is written to data/faces/aligned/.
- Detection rows are stored as status='detected'. They are deliberately not returned by the people API.
- Existing ignored_faces boxes are matched by media, frame timestamp (±250 ms), and IoU > 0.5. Matches are discarded.
- Stage-3 errors remain real processing errors. Missing or invalid weights are never represented as a successful empty detection.

### Pass B — embeddings and grouping (supplemental stage 8)

The face worker is a separate durable background queue. It consumes only face_regions.status='detected', so it does not run SFace against blank landscapes or screenshots that have no detections. It also has a file-level backfill queue (face_scan_jobs) for existing archives.

- SFace generates a 128-dimensional feature from the aligned crop. Features and profile centroids are normalized float32 blobs in SQLite.
- The worker compares new features with known profile centroids using SFace cosine matching. Manually named profiles use a 0.42 threshold; automatic profiles use 0.45. A 0.025 score margin is required to avoid ambiguous assignments.
- Unmatched faces are grouped in bounded batches by cosine similarity, then added to durable profiles named «Человек N».
- A profile containing faces from one distinct media item is marked single and shown in the collapsible «Одиночные лица (прохожие)» section.
- A face row becomes status='clustered' only after a feature and profile assignment are committed. Only clustered rows appear in the people UI.

Stage 8 deliberately runs independently of the strict catalog-wide stages 1–7 barrier. This keeps the established OCR/Whisper/Vision/indexing checkpoints and resume semantics intact while allowing face features to be calculated as soon as early detections exist. A stage-8 failure does not rewrite a successful stage-3 result.

## Model lifecycle and offline CI

Weights are downloaded on demand to backend/data/models/faces/ (or the configured GraphSieve data directory). Downloads use a temporary .part file, verify exact byte size and SHA-256, and atomically rename only after validation.

| Model | Expected size | SHA-256 |
| --- | ---: | --- |
| YuNet face_detection_yunet_2023mar.onnx | 232,589 bytes | 8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4 |
| SFace face_recognition_sface_2021dec.onnx | 38,696,353 bytes | 0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79 |

The installer is lazy; importing backend modules does not perform network access. When the CI environment variable is true, the automatic installer fails closed if weights are missing. CI syntax/build tests therefore do not download or require ONNX files. For an offline runtime, preload both verified files into the models directory.

## Feedback and profile memory

- Renaming sets manual_name=true; later automatic scans never replace the name.
- «Подтвердить» sets is_verified=true. Verified embeddings receive weight ×2.5 in the profile centroid.
- Moving faces transfers ownership and marks the moved rows verified for the target profile.
- Merging transfers rows to the surviving profile and recomputes its weighted centroid.
- «Ошибка / Лица нет» removes the face row and stores its media ID, timestamp and bounding box in ignored_faces. Future detections are checked against this list.
- After profile mutations, centroids are recomputed and unverified single-face rows are re-evaluated. Ambiguous matches are left untouched.

User actions and SFace clustering share a mutation lock so a background batch cannot silently overwrite a manual correction.

## SQLite schema and compatibility

The normal startup migration is additive. It adds the new face_regions fields and creates face_profiles, ignored_faces, and face_scan_jobs without rebuilding the database. Existing Haar-cascade rows are labelled legacy; they are not shown as people and are not passed to SFace. Source media is never deleted. The rescan action removes only unverified automatic detections and preserves manually named profiles and the ignore list.

## API surface

- GET /api/faces — people and single profiles; only clustered face rows are included.
- GET /api/faces/models, POST /api/faces/models/download — local model state and on-demand download.
- GET /api/faces/profiles/{id}/regions?after=0&limit=48&view=faces|media — cursor pagination for the face-only or full-media view.
- PATCH /api/faces/profiles/{id} — persistent rename.
- POST /api/faces/profiles/{id}/verify, POST /api/faces/regions/move, POST /api/faces/profiles/merge, POST /api/faces/regions/ignore — feedback actions.
- POST /api/faces/re-evaluate, POST /api/faces/rescan, POST /api/faces/retry-errors — maintenance actions.
- GET /api/faces/worker/status — scan/vectorization queue state.

All mutations require an administrator role, matching the existing GraphSieve API write policy. Profile and media responses still pass through the existing protected-media visibility checks.
