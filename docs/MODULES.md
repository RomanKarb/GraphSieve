# Local modules manager

RoSH Memory stores module configuration in `backend/data/module-registry.json` (inside the configured data directory). It does not store secrets there.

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
