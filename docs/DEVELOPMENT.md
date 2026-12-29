# Development setup

## Toolchain

- Python 3.12+
- Node.js 22+
- npm
- Optional for integration work: Ollama, FFmpeg/ffprobe, Tesseract OCR

## Backend

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

For Linux/macOS, activate with `source .venv/bin/activate` and run the same `uvicorn` command. The Windows one-click scripts are not intended for those systems.

## Frontend

In another terminal:

```powershell
cd frontend
npm install
npm run dev
```

Vite proxies `/api` and `/ws` to `http://127.0.0.1:8000` by default. Use local development only; do not expose the dev server to an untrusted network.

## Checks

```powershell
python -m compileall -q service.py backend/app desktop/windows
cd frontend
npm run build
```

The CI workflow runs backend syntax checks and the frontend production build. It does not start Ollama or run the entire media pipeline against real media.

## Configuration

Copy `backend/.env.example` to `backend/.env`. Keep real credentials and machine-specific settings out of version control. Document new settings in `.env.example` with safe defaults and update the docs.
