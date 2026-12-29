# Privacy, 18+ content, and local data handling

RoSH Memory is local-first. Original media is read from folders you explicitly connect; the application is not designed to upload personal media to a hosted RoSH service.

## Local data

The configured data directory (default: `backend/data/`) stores media metadata, AI descriptions, OCR text, speech transcripts, vectors, graph relationships, thumbnails, extracted video frames, account records, session records, and authentication secrets. Original files stay in the source folders. Back up the data directory and source media separately.

## 18+ classification and hiding

RoSH Memory has multiple independent privacy signals:

1. **Manual media flag.** An administrator can mark any individual image or video as 18+. The flag belongs to the media record, not to its group membership.
2. **Folder/path markers.** Explicit markers such as `18+`, `NSFW`, `adult`, and selected Russian terms cause media under that path to be hidden during scanning or monitoring.
3. **Local AI classification.** When automatic adult classification is enabled and a vision analysis is run, the configured model can report adult content and a confidence score. High-confidence positives are marked as confirmed; uncertain positives remain hidden as suspected and should be reviewed.
4. **Protected groups.** A group can be protected as 18+. Files added to such a group receive a persistent file-level privacy flag. Removing the membership or deleting the group does not clear that flag.

A manual review can explicitly mark an item safe and override path/AI heuristics for that item. It does not override membership in another protected group. To make an item public, remove it from protected groups and explicitly clear its individual 18+ flag.

Automated classification is probabilistic and is not guaranteed to detect every adult image or video. It can produce false negatives and false positives. Review uncertain items and manually mark sensitive material. Do not rely on this feature as legal age verification, content moderation certification, or a substitute for human review.

## Access control

- The owner controls whether each account may view adult content (`can_view_adult`). Accounts without permission do not receive protected media metadata or direct media access.
- A protected group may be restricted to owner/admin, selected users, or a separate group password.
- The global 18+ vault can require an additional password. A configured vault password remains an access requirement even if the visual shield/plate is disabled. Successful unlock is scoped to the current session and expires after 20 minutes.
- Locked responses use a redacted placeholder; thumbnail and original-media endpoints repeat the authorization check server-side.
- Passwords are hashed using Argon2. Group and global unlocks are session-scoped.

Ordinary groups and the rest of the media library are shared among accounts. Fine-grained user permissions currently apply to protected 18+ groups, not every ordinary group.

## Network and third-party components

Internet access is needed for initial dependency/model downloads. Ollama inference is local when using a local Ollama server. Do not configure cloud endpoints if you need strictly local inference. LAN access uses the browser client port; do not expose it directly to the public internet. Plain HTTP does not encrypt LAN traffic. Use a trusted network, VPN, and HTTPS/TLS where appropriate.

## Diagnostics

Redact filesystem paths, account names, IP addresses, cookies, access/refresh tokens, auth secrets, EXIF GPS coordinates, OCR, transcripts, filenames, and private media from logs/issues. Never publish personal media, application databases, or runtime secrets.


## Password-guessing protection

Global vault and protected-group password checks are throttled per user and protection scope. Five failed attempts trigger a 15-minute cooldown. Successful verification resets the failure counter. The attempt counter is stored locally in the application database.
