# Backups and restore

Backups are configured by an administrator in Settings. The destination is a folder writable by the account running the RoSH Memory backend. Automatic intervals are measured in hours; on-demand backup is also available. A retention limit keeps only the configured newest number of RoSH archives in the destination.

A backup contains:

- a consistent SQLite snapshot of application records (users, access control, catalog structure, media metadata, group membership, jobs, settings and SHA-256 fingerprints);
- the local Kuzu graph database and local Qdrant index when present;
- model/network/application configuration and a manifest.

Original media files are intentionally not copied. They remain in their original folders; keep those folders backed up separately if you need copies of the actual photos and videos.

## Encryption

Encrypted archives use AES-256-GCM with a key derived from the supplied passphrase using scrypt. The passphrase is not written to the configuration file. For scheduled encrypted backups it is held in process memory after entering it in the settings UI; after a server restart, enter it again before scheduled encrypted backups can resume. If the passphrase is lost, the encrypted archive cannot be recovered.

## Fingerprints and re-analysis

The SQLite snapshot preserves each media record's SHA-256 fingerprint, file metadata, analysis status and associated database relationships. This is lightweight compared with copying media files and allows the restored library to recognize already-indexed files. Re-analysis may still be required if source files changed, an AI model changed incompatibly, or derived indexes are missing/corrupt.

## Restore

Stop RoSH Memory before restoring. Extract the archive to a temporary directory, verify `manifest.json`, then restore the SQLite database and `indexes/graph` and `indexes/qdrant` to the configured data paths. Restore settings selectively; do not overwrite fresh authentication secrets blindly. For `.roshenc`, decrypt with the same passphrase using the matching RoSH Memory restore workflow (planned separately); do not rename the encrypted file to `.zip`.

The current release creates backups but does not yet provide a one-click restore UI. Keep an additional copy of important backups on a separate physical device.
