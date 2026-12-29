# Publishing RoSH Memory on GitHub

This checklist is for the first public repository upload.

## 1. Create the repository

1. On GitHub, create a new **public** repository.
2. Do not ask GitHub to create a README, `.gitignore`, or license file: this project already contains them.
3. Choose a repository name, for example `rosh-memory`.

## 2. Replace repository URL placeholders

Before pushing, replace every `OWNER/REPOSITORY` placeholder with the actual GitHub path, for example `your-account/rosh-memory`.

Files containing repository URL placeholders:

- `README.md`
- `README.en.md`
- `.github/ISSUE_TEMPLATE/config.yml`
- `GITHUB_PUBLISHING.md` (examples in the Git commands)

In VS Code, use **Ctrl+Shift+H** and search for `OWNER/REPOSITORY` across the workspace.

## 3. Check what will be published

From the project root:

```powershell
git init
git status --short
```

Review the output before staging. The following must **not** be committed:

- `.runtime/`
- `backend/.venv/`, `frontend/node_modules/`
- `backend/.env` (only `.env.example` is public)
- `backend/data/`, SQLite files, Qdrant/Kuzu data
- `*.key`, `*.pem`, tokens, passwords, local logs
- personal photographs, videos, screenshots, OCR text, or transcripts

The root `.gitignore` excludes these paths, but always review `git status` manually. Git ignore rules do not remove files that were already tracked in a previous commit.

## 4. Create the first commit and push

```powershell
git add .
git status --short
git diff --cached --stat
git commit -m "Update: RoSH Memory 0.7.0"
git branch -M main
git remote add origin https://github.com/OWNER/REPOSITORY.git
git push -u origin main
```

Replace `OWNER/REPOSITORY` in the remote URL with your actual account and repository. If Git asks for your identity, configure `git config user.name` and `git config user.email` first.

## 5. Configure repository security

After the first push:

1. Open **Settings → Security → Code security and analysis**.
2. Enable **Private vulnerability reporting** if it is available for the repository.
3. Keep GitHub Actions enabled so `.github/workflows/ci.yml` can build the frontend and check Python syntax.
4. Review Dependabot alerts and pull requests.
5. Add repository topics such as `self-hosted`, `local-first`, `ai`, `photo-management`, `video-management`, `ollama`, `fastapi`, and `react` if they accurately describe the current project.

## 6. License and ownership check

The repository is marked **GPL-3.0-only**. Before making it public, make sure you have the right to publish every first-party file in the repository under GPL-3.0-only. Do not include code copied from another project unless its license permits this and the required notices are preserved.

The GPL license for RoSH Memory does not relicense dependencies, Ollama, FFmpeg builds, Tesseract, or model weights. See `THIRD_PARTY_NOTICES.md`. Make sure no private media or user data is included in test fixtures or screenshots.

This checklist is practical project guidance, not legal advice.
