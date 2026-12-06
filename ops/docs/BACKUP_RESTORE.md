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

## 客户端加密与离机副本

离机前必须先做客户端加密；解密密钥独立存放，不进备份目录。使用本机 `openssl enc -aes-256-cbc -pbkdf2`（无需额外 Python 包）。

生成密钥（仅一次，权限 600）：

```bash
python3.11 -c "import secrets; print(secrets.token_urlsafe(32))" > /path/to/vault-backup.key
chmod 600 /path/to/vault-backup.key
```

备份并加密：

```bash
python3.11 ops/scripts/vault_backup.py \
  --vault /home/<user>/vault \
  --dest /home/<user>/ops-backups/vault \
  --keep 7 \
  --encrypt \
  --encrypt-key-file /path/to/vault-backup.key
```

校验加密包（解密到隔离目录后再 verify）：

```bash
python3.11 ops/scripts/vault_backup.py \
  --verify-enc /home/<user>/ops-backups/vault/<stamp>.tar.gz.enc \
  --encrypt-key-file /path/to/vault-backup.key \
  --decrypt-to /home/<user>/ops-backups/vault-restore-drill/enc-<stamp>
```

说明：明文目录仍可本机保留（默认 keep=7）；离机只拷贝 `.tar.gz.enc`。亦可用环境变量 `AI_HUB_VAULT_BACKUP_KEY_FILE` 指向密钥文件。周归档（保留 4 份）由运维另行拷贝加密包到周目录，本工具每日 prune 只作用于明文 stamp 目录。
