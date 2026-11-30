# Backup and restore

Treat SQLite files, Parquet datasets, generated reports, provider credentials,
release manifests and Caddy certificate storage as protected server data. Keep
them outside the Git checkout with least-privilege ownership.

## Backup

1. Record the application Git SHA and image digest.
2. Use SQLite's online backup API or `.backup`; do not rely on copying a live file.
3. Copy immutable Parquet files and reports into a timestamped backup directory.
4. Create checksums and encrypt the archive before it leaves the host.
5. Test the archive in an isolated directory and record a sanitized result.

## Restore

Restore is always a separately approved operation. Stop writers, verify archive
checksums, restore into a new path, run `PRAGMA integrity_check`, and validate
against the restored copy before changing any active path. Image rollback never
performs a data restore.
