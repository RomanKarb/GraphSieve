# Contributing to GraphSieve

Thanks for considering a contribution! Bug reports, documentation improvements, UI fixes, performance work, and thoughtful feature proposals are welcome.

## Before opening an issue

- Search existing issues and discussions for duplicates.
- Use synthetic sample media. Do not attach private photos, videos, screenshots, transcripts, database files, authentication tokens, or real filesystem paths.
- Include your OS, Python version, Node version, GPU (if relevant), Ollama version, selected model names, and sanitized logs.
- Do not publish an unpatched security vulnerability in a public issue; follow [SECURITY.md](SECURITY.md).

## Development environment

The supported one-click installer targets Windows 10/11 x64. For manual development, install Python 3.12+, Node.js 22+, and optional tools (Ollama, FFmpeg, Tesseract).

### Backend

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

### Frontend

Open a second terminal:

```powershell
cd frontend
npm install
npm run dev
```

The Vite development server proxies `/api` and `/ws` to `http://127.0.0.1:8000` by default.

## Before submitting a pull request

Run the checks relevant to your change:

```powershell
python -m compileall -q service.py backend/app desktop/windows
cd frontend
npm install
npm run build
```

Also test the affected feature manually. For changes to media processing, test with synthetic or redistributable fixtures and note which optional tools/models were available.

## Code and documentation guidelines

- Keep originals immutable. Never add code that silently moves, renames, modifies, or deletes source media.
- Keep local paths, credentials, database state, model caches, and user media out of commits.
- Keep expensive AI work in background tasks and make it resumable where practical.
- Keep API responses and permissions consistent with the owner/admin/viewer role model.
- Prefer small, focused pull requests with a clear problem statement and test notes.
- Document new configuration variables in `backend/.env.example` and the README/docs.
- Add `SPDX-License-Identifier: GPL-3.0-only` notices to new first-party source files where appropriate.
- Do not vendor third-party source or model weights without checking their licenses and adding the required notices.

## Licensing contributions

By submitting a contribution, you agree that your contribution is provided under the project's **GPL-3.0-only** license. You retain copyright in your contribution; the project receives the rights needed to distribute it under that license. If your contribution includes code from another source, identify it and its license in the pull request.

## Pull requests

A good PR includes:

1. What problem it solves.
2. What changed and why.
3. How it was tested (commands, environment, results).
4. Screenshots for visible UI changes, using synthetic data only.
5. Any migrations, config changes, or known limitations.

## Version

Don't change verison.json
