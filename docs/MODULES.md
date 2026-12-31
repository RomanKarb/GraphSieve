# Local modules manager

GraphSieve stores module configuration in `backend/data/module-registry.json` (inside the configured data directory). It does not store secrets there.

## Discovery

The scanner checks Python imports, `PATH`, common Windows installation locations, saved custom paths, and the configured Ollama HTTP endpoint. It never searches the entire disk recursively. Use the editable path field when a program is installed in a non-standard location.

## Managed modules

Python packages are installed into the currently running project virtual environment using that environment's `python -m pip`. Core packages (Kuzu, Qdrant, Faster-Whisper, and PySceneDetect) are protected against accidental uninstall. Optional packages can be removed from this venv. This does not delete models, media, indexes, or user files.

External applications are managed only through explicit allowlisted Windows Package Manager IDs: Ollama, Tesseract OCR, and FFmpeg. `winget` must be installed and available. External app removal invokes `winget uninstall` for the exact known package ID; arbitrary paths are never deleted.

## Audio engines

- **Faster-Whisper**: default; CPU int8 path is used by the current worker.
- **WhisperX**: supported adapter; heavier dependencies and alignment/model requirements.
- **Vosk**: install the Python package and set its module path to an extracted Vosk language-model directory.
- **whisper.cpp**: install `whisper-cli.exe`, set its executable path, and place a compatible `ggml-<model>.bin` file in `.runtime/models/` (for example `ggml-base.bin`).
- **sherpa-onnx**: listed as a future option; it is deliberately disabled in the selector until a model-configurable adapter is implemented.

If a selected engine or its model files are missing, transcription returns no transcript rather than silently pretending another engine was used.

## Model recommendations

The Auto recommendation is a heuristic based on logical CPU count, system RAM, and NVIDIA VRAM detected through `nvidia-smi`. It suggests model sizes; it does not download large Ollama models automatically and cannot guarantee performance on every GPU/driver. Confirm the recommendation in the AI Models page and pull the model explicitly.

SigLIP requires both PyTorch and Transformers. For NVIDIA acceleration, install a PyTorch build matching the local CUDA/driver setup; the generic pip install may be CPU-only.

## First-run wizard

After creating the first owner account, the wizard scans modules, shows hardware and can install managed Python packages. External applications are separate explicit actions in Settings → Modules. The wizard can be closed and reopened from Settings.


## Installation locations (0.11.3)

Python modules are installed into `backend/.venv`. `whisper.cpp` is downloaded and extracted into `.runtime/tools/whisper.cpp` (its GGML speech model is a separate download). Ollama, FFmpeg and Tesseract use their supported Windows installers when selected; those installers may use system-managed locations and are not forcibly redirected into the project because some packages ignore portable location flags.

## RAW photos and audio

Camera RAW decoding is provided by the optional rawpy / LibRaw module. The gallery first extracts the camera-embedded JPEG preview; full sensor development is used only when that preview is unavailable. If rawpy is not installed, ordinary Pillow-readable images still work and unsupported RAW files report a clear decoder error instead of being silently treated as JPEG.

Audio metadata is read with Mutagen (a lightweight core dependency); FFprobe is the metadata fallback. The optional SoundFile package is used only when FFmpeg cannot decode a bounded sample. Acoustic features are calculated from a maximum 30-second central window, not by reading a complete long recording into RAM. webrtcvad-wheels provides an optional VAD accelerator; the audio pipeline retains a conservative signal-feature fallback if it is absent. Faster-Whisper is invoked only when that VAD/evidence pass indicates speech or vocals.

rawpy, soundfile and webrtcvad are exposed in Settings → Modules and can be installed into the project virtual environment. They are intentionally optional so minimal CI and deployments without RAW/audio workloads do not need native codec wheels.


## Face-recognition models

Settings → Modules → AI models exposes the local face-model pair:
- **YuNet / FaceDetectorYN** — lightweight early detection. It records bbox, confidence and five landmarks and creates aligned 112×112 crops; it does not create people profiles or embeddings.
- **AdaFace IR-101 WebFace12M** — stage-8 backbone embeddings, 512D. The model file is the pinned Hugging Face `model.safetensors` artifact (~261 MB), SHA-256 verified before load. Only the iResNet backbone is instantiated; training classifier and optimizer tensors are not used.

The AdaFace model card shows filename, published size, actual downloaded byte count, SHA-256, verification state, download progress and active inference backend. The explicit **Перепроверить SHA-256** action rereads the file and checks the pinned digest without loading PyTorch. The download action streams to a temporary file and never exposes a partially downloaded checkpoint as installed.

The module manager installs the small `safetensors` reader separately from the shared PyTorch runtime. The existing `pytorch_cuda` manager performs the NVIDIA capability check and chooses a compatible CUDA wheel where available; otherwise it prepares the CPU build. Actual model inference status is reported as **PyTorch CUDA** or **PyTorch CPU** after the first successful load. YuNet does not import PyTorch.

AdaFace preprocessing follows the selected HF checkpoint's RGB input contract. Persisted OpenCV BGR crops are converted to RGB once, normalized with `(x / 255 - 0.5) / 0.5`, and evaluated in inference mode with horizontal-flip TTA.
