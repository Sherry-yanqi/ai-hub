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

## vault_backup.py（本机 Vault 备份）

- 工具位置：`ops/scripts/vault_backup.py`
- 备份：
  ```bash
  python3.11 ops/scripts/vault_backup.py \
    --vault /home/lixianrui/vault \
    --dest /home/lixianrui/ops-backups/vault \
    --keep 14
  ```
- 干跑：增加 `--dry-run`
- 校验：
  ```bash
  python3.11 ops/scripts/vault_backup.py --verify /home/lixianrui/ops-backups/vault/<时间戳目录>
  ```

说明：只备份 `ledger/*.sqlite` 与 `outputs/quota/*.json`；不备份 `.env` 与名称含 `key`、`token`、`secret` 的文件；备份目录权限 700，文件权限 600，并生成 `manifest.json`。

恢复：恢复仍须单独批准。先停止写入，使用 `--verify` 校验备份，将数据恢复到新路径，对 SQLite 再次执行 `PRAGMA integrity_check`，确认无误后再替换生产路径。  
定时备份：本工具未自动加入 crontab；如需定时执行，须宪睿批准。
