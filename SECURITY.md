# Security Policy

## Supported versions

Security fixes are currently intended for the latest source on the default branch. The project is pre-release software; no release line has a formal long-term support guarantee yet.

## Reporting a vulnerability

**Do not report exploitable vulnerabilities in a public issue.** Use GitHub's private vulnerability reporting / Security Advisories for this repository. If private reporting is not enabled, contact the repository maintainers privately before publishing any details.

Please include:

- A concise description and impact.
- Affected version/commit and deployment mode (localhost or LAN).
- Reproduction steps using a test account and synthetic data.
- Relevant sanitized logs or a proof of concept.
- Any suggested mitigation.

Do not include real user media, passwords, cookies, refresh/access tokens, signing keys, database dumps, or unredacted IP addresses.

## Deployment guidance

- Do not expose RoSH Memory directly to the public internet.
- Do not forward the client port from a router to the internet.
- Plain HTTP on a LAN is not encrypted. Use a VPN and HTTPS/TLS for untrusted networks.
- Keep `backend/.env`, `backend/data/`, `.runtime/`, and all database/secret files private.
- Use strong unique passwords and remove accounts that no longer need access.
- Keep Windows, Node.js, Python runtime, Ollama, FFmpeg, and dependencies updated.

The authentication and LAN features have not undergone an independent professional security audit. Treat the current release as pre-release software.
