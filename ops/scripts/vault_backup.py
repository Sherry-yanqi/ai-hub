
#!/usr/bin/env python3
"""本机 Vault 备份与校验工具。

只做本机文件级备份：ledger/*.sqlite 使用 SQLite 在线备份 API，
outputs/quota/*.json 使用普通复制。不备份 .env，也不备份名称含
key/token/secret 的文件。可选客户端 openssl AES-256-CBC 加密打包（离机副本前必用）；
解密密钥只从独立密钥文件读取，不进备份目录。

保留策略：每日明文 stamp 目录默认 keep=7（--keep）；周归档用 --archive-weekly
把日备目录下最新 .tar.gz.enc 另存到 --weekly-dest，默认滚动保留 4 份（--weekly-keep）。
定时 crontab 由运维挂载（日备与周归档各一条），本模块不自建调度。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.vault_paths import vault_dir

DEFAULT_KEEP = 7
DEFAULT_WEEKLY_KEEP = 4
SENSITIVE_MARKS = ("key", "token", "secret")
MANIFEST_NAME = "manifest.json"
TOOL_NAME = "vault_backup"


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sensitive(rel: Path) -> bool:
    for part in rel.parts:
        lowered = part.lower()
        if any(mark in lowered for mark in SENSITIVE_MARKS):
            return True
        if lowered == ".env" or lowered.startswith(".env.") or lowered.endswith(".env"):
            return True
    return False


def _chmod_dir(path: Path) -> None:
    os.chmod(path, stat.S_IRWXU)


def _chmod_file(path: Path) -> None:
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chmod_dir(path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_integrity(path: Path) -> str:
    conn = None
    try:
        try:
            conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        except sqlite3.Error:
            conn = sqlite3.connect(path)
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        if not rows:
            return "unknown"
        return ";".join(str(row[0]) for row in rows)
    except (OSError, sqlite3.Error):
        return "unreadable"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _backup_sqlite(src: Path, dst: Path) -> str:
    """SQLite 在线备份并做完整性检查。

    备份失败或 integrity 非 ok 时，在 finally 中删除半成品 dst，
    防止残留文件在 prune/verify 等复用场景中造成污染。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = None
    target = None
    integrity = "unknown"
    try:
        try:
            source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True)
        except sqlite3.Error:
            source = sqlite3.connect(src)
        target = sqlite3.connect(dst)
        source.backup(target)
        rows = target.execute("PRAGMA integrity_check").fetchall()
        if rows:
            integrity = ";".join(str(row[0]) for row in rows)
    finally:
        for conn in (target, source):
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        if integrity != "ok":
            # 备份失败或完整性异常时不留半成品文件
            dst.unlink(missing_ok=True)
    return integrity


def _copy_regular(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _collect_files(vault: Path) -> list[Path]:
    files: list[Path] = []
    ledger = vault / "ledger"
    if ledger.is_dir():
        files.extend(
            path
            for path in sorted(ledger.glob("*.sqlite"))
            if path.is_file() and not path.is_symlink()
        )
    quota = vault / "outputs" / "quota"
    if quota.is_dir():
        files.extend(
            path
            for path in sorted(quota.glob("*.json"))
            if path.is_file() and not path.is_symlink()
        )
    allowed: list[Path] = []
    for path in files:
        rel = path.relative_to(vault)
        if _sensitive(rel):
            continue
        allowed.append(path)
    allowed.sort(key=lambda path: path.relative_to(vault).as_posix())
    return allowed


def _read_manifest(directory: Path) -> dict | None:
    manifest_path = directory / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict) and payload.get("tool") == TOOL_NAME:
        return payload
    return None


def _prune_candidates(dest: Path, keep: int) -> list[Path]:
    if not dest.is_dir():
        return []
    dirs: list[Path] = []
    for entry in dest.iterdir():
        if entry.is_dir() and not entry.is_symlink() and _read_manifest(entry) is not None:
            dirs.append(entry)
    dirs.sort(key=lambda path: path.name)
    if keep <= 0:
        return dirs
    if len(dirs) <= keep:
        return []
    return dirs[: len(dirs) - keep]


def _prune(dest: Path, keep: int, *, dry_run: bool = False) -> list[str]:
    removed: list[str] = []
    for old in _prune_candidates(dest, keep):
        companions = [
            dest / (old.name + ".tar.gz"),
            dest / (old.name + ".tar.gz.enc"),
        ]
        if not dry_run:
            shutil.rmtree(old)
            for companion in companions:
                if companion.is_file() or companion.is_symlink():
                    companion.unlink()
                    removed.append(companion.name)
        else:
            for companion in companions:
                if companion.exists():
                    removed.append(companion.name)
        removed.append(old.name)
    return removed


def _list_weekly_enc_files(weekly_dest: Path) -> list[Path]:
    if not weekly_dest.is_dir():
        return []
    files = [
        entry
        for entry in weekly_dest.iterdir()
        if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".tar.gz.enc")
    ]
    files.sort(key=lambda path: path.name)
    return files


def _prune_weekly_enc(weekly_dest: Path, keep: int, *, dry_run: bool = False) -> list[str]:
    files = _list_weekly_enc_files(weekly_dest)
    if keep <= 0:
        victims = files
    elif len(files) <= keep:
        victims = []
    else:
        victims = files[: len(files) - keep]
    removed: list[str] = []
    for old in victims:
        if not dry_run:
            old.unlink()
        removed.append(old.name)
    return removed


def _newest_daily_enc(dest: Path) -> Path | None:
    if not dest.is_dir():
        return None
    files = [
        entry
        for entry in dest.iterdir()
        if entry.is_file() and not entry.is_symlink() and entry.name.endswith(".tar.gz.enc")
    ]
    if not files:
        return None
    files.sort(key=lambda path: path.name)
    return files[-1]


def run_archive_weekly(args: argparse.Namespace) -> int:
    """Copy newest daily encrypted archive into weekly-dest and prune to weekly-keep."""
    dest = Path(args.dest or vault_dir().parent / "ops-backups/vault").expanduser()
    weekly_dest = Path(getattr(args, "weekly_dest", "") or "").expanduser()
    keep = max(0, int(getattr(args, "weekly_keep", DEFAULT_WEEKLY_KEEP)))
    source_arg = (getattr(args, "source_enc", None) or "").strip()

    if not str(weekly_dest):
        print("vault_backup failed: weekly_dest_required", file=sys.stderr)
        return 1

    if source_arg:
        source = Path(source_arg).expanduser()
        if not source.is_file():
            print(f"vault_backup failed: source_enc_missing {source}", file=sys.stderr)
            return 1
    else:
        source = _newest_daily_enc(dest)
        if source is None:
            print(f"vault_backup failed: daily_enc_missing under {dest}", file=sys.stderr)
            return 1

    target = weekly_dest / source.name
    if args.dry_run:
        would_prune = _prune_weekly_enc(weekly_dest, keep, dry_run=True)
        # Simulate presence of the new/copied file for prune preview when it is new.
        if not target.exists():
            simulated = _list_weekly_enc_files(weekly_dest) + [target]
            simulated = sorted({p.name: p for p in simulated}.values(), key=lambda p: p.name)
            if keep > 0 and len(simulated) > keep:
                would_prune = [p.name for p in simulated[: len(simulated) - keep]]
            else:
                would_prune = []
        plan = {
            "dry_run": True,
            "archive_weekly": True,
            "source_enc": str(source),
            "weekly_dest": str(weekly_dest),
            "would_copy": str(target),
            "would_prune_weekly": would_prune,
            "weekly_keep": keep,
        }
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    _ensure_dir(weekly_dest)
    copied = False
    if target.exists():
        if _sha256(target) != _sha256(source):
            print(f"vault_backup failed: weekly_target_hash_mismatch {target}", file=sys.stderr)
            return 1
    else:
        shutil.copy2(source, target)
        _chmod_file(target)
        copied = True

    try:
        pruned = _prune_weekly_enc(weekly_dest, keep, dry_run=False)
    except OSError as exc:
        print(f"vault_backup weekly prune failed: {exc}", file=sys.stderr)
        return 1

    kept = [path.name for path in _list_weekly_enc_files(weekly_dest)]
    payload = {
        "ok": True,
        "archive_weekly": True,
        "source_enc": str(source),
        "weekly_enc": str(target),
        "copied": copied,
        "weekly_kept": kept,
        "pruned": pruned,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def _resolve_encrypt_key_file(key_file: str | Path) -> Path:
    path = Path(key_file).expanduser()
    if not path.is_file():
        raise RuntimeError(f"encrypt_key_missing {path}")
    if path.stat().st_size < 16:
        raise RuntimeError("encrypt_key_too_short")
    return path


def _encrypt_backup_dir(backup_dir: Path, key_file: str | Path) -> Path:
    """Tar.gz the backup directory then openssl-encrypt; returns .tar.gz.enc path."""
    key_path = _resolve_encrypt_key_file(key_file)
    archive = backup_dir.parent / (backup_dir.name + ".tar.gz")
    enc_path = Path(str(archive) + ".enc")
    if enc_path.exists() or archive.exists():
        raise RuntimeError("encrypt_target_exists")
    try:
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(backup_dir, arcname=backup_dir.name)
        # AES-256-CBC + PBKDF2; passphrase from dedicated key file (not in backup tree).
        completed = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-256-cbc",
                "-pbkdf2",
                "-salt",
                "-in",
                str(archive),
                "-out",
                str(enc_path),
                "-pass",
                f"file:{key_path}",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode != 0:
            enc_path.unlink(missing_ok=True)
            raise RuntimeError(f"openssl_encrypt_failed:{completed.returncode}")
        _chmod_file(enc_path)
    finally:
        archive.unlink(missing_ok=True)
    return enc_path


def decrypt_backup_archive(enc_path: Path, key_file: str | Path, dest_dir: Path) -> Path:
    """Decrypt .tar.gz.enc into dest_dir; returns extracted backup root."""
    key_path = _resolve_encrypt_key_file(key_file)
    enc_path = Path(enc_path)
    _ensure_dir(dest_dir)
    tar_path = dest_dir / (enc_path.name[:-4] if enc_path.name.endswith(".enc") else enc_path.name)
    if not tar_path.name.endswith(".tar.gz"):
        tar_path = dest_dir / (enc_path.stem + ".tar.gz")
    completed = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-in",
            str(enc_path),
            "-out",
            str(tar_path),
            "-pass",
            f"file:{key_path}",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        tar_path.unlink(missing_ok=True)
        raise RuntimeError(f"openssl_decrypt_failed:{completed.returncode}")
    _chmod_file(tar_path)
    with tarfile.open(tar_path, "r:gz") as tar:
        try:
            tar.extractall(dest_dir, filter="data")
        except TypeError:
            tar.extractall(dest_dir)
    tar_path.unlink(missing_ok=True)
    for child in sorted(dest_dir.iterdir()):
        if child.is_dir() and (child / MANIFEST_NAME).is_file():
            return child
    raise RuntimeError("decrypt_manifest_missing")



def run_backup(args: argparse.Namespace) -> int:
    vault = Path(args.vault or vault_dir()).expanduser()
    dest = Path(args.dest or vault_dir().parent / "ops-backups/vault").expanduser()
    keep = max(0, int(args.keep))

    if not vault.is_dir():
        print(f"vault_backup failed: vault_missing {vault}", file=sys.stderr)
        return 1

    files = _collect_files(vault)
    if args.dry_run:
        plan = {
            "dry_run": True,
            "vault": str(vault),
            "dest": str(dest),
            "would_backup": [path.relative_to(vault).as_posix() for path in files],
            "would_prune": [path.name for path in _prune_candidates(dest, keep)],
        }
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    _ensure_dir(dest)
    stamp = _timestamp()
    target_root = dest / stamp
    if target_root.exists():
        print(f"vault_backup failed: target_exists {target_root}", file=sys.stderr)
        return 1
    _ensure_dir(target_root)

    entries: list[dict] = []
    try:
        for src in files:
            rel = src.relative_to(vault)
            dst = target_root / rel
            if src.suffix.lower() == ".sqlite":
                integrity = _backup_sqlite(src, dst)
                if integrity != "ok":
                    raise RuntimeError(f"sqlite integrity_check_failed {rel.as_posix()}: {integrity}")
            else:
                _copy_regular(src, dst)
                integrity = None
            _chmod_file(dst)
            size = dst.stat().st_size
            sha = _sha256(dst)
            entries.append(
                {
                    "path": rel.as_posix(),
                    "size": size,
                    "sha256": sha,
                    "integrity": integrity,
                }
            )
    except Exception as exc:
        shutil.rmtree(target_root, ignore_errors=True)
        print(f"vault_backup failed: {exc}", file=sys.stderr)
        return 1

    manifest = {
        "schema": 1,
        "tool": TOOL_NAME,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "vault": str(vault),
        "files": entries,
    }
    manifest_path = target_root / MANIFEST_NAME
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _chmod_file(manifest_path)

    try:
        _prune(dest, keep, dry_run=False)
    except OSError as exc:
        print(f"vault_backup prune failed: {exc}", file=sys.stderr)
        return 1

    enc_path = None
    key_file = getattr(args, "encrypt_key_file", None) or ""
    if getattr(args, "encrypt", False) or key_file:
        if not key_file:
            print("vault_backup failed: encrypt_requires_key_file", file=sys.stderr)
            return 1
        try:
            enc_path = _encrypt_backup_dir(target_root, key_file)
        except Exception as exc:
            print(f"vault_backup encrypt failed: {exc}", file=sys.stderr)
            return 1

    payload = {"ok": True, "backup_dir": str(target_root), "files": len(entries)}
    if enc_path is not None:
        payload["encrypted_archive"] = str(enc_path)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def run_verify(backup_dir: str) -> int:
    root = Path(backup_dir).expanduser()
    manifest = _read_manifest(root)
    if manifest is None:
        print("vault_backup verify failed: manifest_missing", file=sys.stderr)
        return 1
    files = manifest.get("files")
    if not isinstance(files, list):
        print("vault_backup verify failed: manifest_files_missing", file=sys.stderr)
        return 1

    base = root.resolve()
    problems: list[str] = []
    for entry in files:
        if not isinstance(entry, dict):
            problems.append("bad_entry")
            continue
        rel = entry.get("path")
        if not isinstance(rel, str) or not rel:
            problems.append("missing_path")
            continue
        candidate = (base / rel).resolve()
        if not candidate.is_relative_to(base):
            problems.append(f"{rel}:path_traversal")
            continue
        if not candidate.is_file():
            problems.append(f"{rel}:missing")
            continue
        try:
            size = candidate.stat().st_size
        except OSError:
            problems.append(f"{rel}:stat_failed")
            continue
        if entry.get("size") != size:
            problems.append(f"{rel}:size")
        try:
            sha = _sha256(candidate)
        except OSError:
            problems.append(f"{rel}:unreadable")
            continue
        if entry.get("sha256") != sha:
            problems.append(f"{rel}:sha256")
        if entry.get("integrity") is not None:
            text = _sqlite_integrity(candidate)
            if text != "ok":
                problems.append(f"{rel}:integrity:{text}")

    if problems:
        print(json.dumps({"ok": False, "problems": problems}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "verified": len(files)}, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Vault 备份与校验工具")
    parser.add_argument("--vault")
    parser.add_argument("--dest")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP, help="daily plaintext dirs to keep (default 7)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify", metavar="BACKUP_DIR")
    parser.add_argument("--encrypt", action="store_true", help="write openssl-encrypted tar.gz.enc beside backup")
    parser.add_argument(
        "--encrypt-key-file",
        default="",
        help="path to openssl passphrase key file (also via AI_HUB_VAULT_BACKUP_KEY_FILE)",
    )
    parser.add_argument(
        "--decrypt-to",
        metavar="DIR",
        help="decrypt an .enc archive into DIR (use with --verify-enc)",
    )
    parser.add_argument(
        "--verify-enc",
        metavar="ENC_FILE",
        help="decrypt ENC_FILE with --encrypt-key-file into --decrypt-to then verify manifest",
    )
    parser.add_argument(
        "--archive-weekly",
        action="store_true",
        help="copy newest daily .tar.gz.enc into --weekly-dest and prune to --weekly-keep",
    )
    parser.add_argument(
        "--weekly-dest",
        default="",
        help="directory for weekly encrypted archives (required with --archive-weekly)",
    )
    parser.add_argument(
        "--weekly-keep",
        type=int,
        default=DEFAULT_WEEKLY_KEEP,
        help="weekly .tar.gz.enc archives to keep (default 4)",
    )
    parser.add_argument(
        "--source-enc",
        default="",
        help="optional explicit .tar.gz.enc to promote (default: newest under --dest)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    key_env = os.environ.get("AI_HUB_VAULT_BACKUP_KEY_FILE", "").strip()
    if not getattr(args, "encrypt_key_file", "") and key_env:
        args.encrypt_key_file = key_env
    if getattr(args, "verify_enc", None):
        if not args.encrypt_key_file or not args.decrypt_to:
            print("vault_backup failed: verify_enc_requires_key_and_decrypt_to", file=sys.stderr)
            return 1
        try:
            extracted = decrypt_backup_archive(Path(args.verify_enc), args.encrypt_key_file, Path(args.decrypt_to))
        except Exception as exc:
            print(f"vault_backup decrypt failed: {exc}", file=sys.stderr)
            return 1
        return run_verify(str(extracted))
    if args.verify:
        return run_verify(args.verify)
    if getattr(args, "archive_weekly", False):
        return run_archive_weekly(args)
    return run_backup(args)


if __name__ == "__main__":
    raise SystemExit(main())
