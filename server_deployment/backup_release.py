"""Private, transaction-consistent pre-release snapshots; never restore live data."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from contextlib import closing


def connect_readonly(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def checked_database(path: Path):
    with closing(connect_readonly(path)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite integrity check failed")


def schema_fingerprint(path: Path) -> str:
    with closing(connect_readonly(path)) as db:
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
        version = db.execute("PRAGMA user_version").fetchone()[0]
    return hashlib.sha256(json.dumps([version, rows]).encode()).hexdigest()


def sync(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def backup_release(directory: Path, previous_image: str, candidate_sha: str) -> Path:
    directory = directory.resolve()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", previous_image):
        raise ValueError("Invalid previous image ID")
    if not re.fullmatch(r"[a-f0-9]{40}", candidate_sha):
        raise ValueError("Invalid candidate commit SHA")
    for name in (".env", "config.yml", "app.db"):
        if not (directory / name).is_file():
            raise FileNotFoundError(f"Missing required production file: {name}")
    root = directory / ".release-backups"
    if root.is_symlink():
        raise RuntimeError("Backup root must not be a symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    # Reserve room for the snapshot, including committed WAL pages and overhead.
    dbpath = directory / "app.db"
    with closing(connect_readonly(dbpath)) as src:
        db_bytes = src.execute("PRAGMA page_count").fetchone()[0] * src.execute("PRAGMA page_size").fetchone()[0]
    needed = db_bytes + sum((directory / n).stat().st_size for n in (".env", "config.yml")) + 16 * 1024**2
    if shutil.disk_usage(root).free < needed:
        raise RuntimeError("Insufficient space for verified release backup")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    pending = root / (".pending-" + stamp)
    final = root / stamp
    pending.mkdir(mode=0o700)
    try:
        for name in (".env", "config.yml"):
            source = directory / name
            before = source.stat()
            shutil.copyfile(source, pending / name)
            after = source.stat()
            if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
                raise RuntimeError("Configuration changed while taking backup")
            (pending / name).chmod(0o600)
        target = pending / "app.db"
        deadline = time.monotonic() + 120
        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("SQLite backup deadline exceeded")
        with closing(connect_readonly(dbpath)) as src, closing(sqlite3.connect(target, timeout=5)) as dst:
            src.backup(dst, pages=128, sleep=.05, progress=progress)
            dst.commit()
        target.chmod(0o600)
        checked_database(target)
        manifest = {
            "previous_image_id": previous_image, "candidate_sha": candidate_sha,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "sqlite_integrity": "ok", "schema_fingerprint": schema_fingerprint(target),
            "files": [".env", "config.yml", "app.db"],
        }
        (pending / "metadata.json").write_text(json.dumps(manifest, indent=2) + "\n")
        (pending / "metadata.json").chmod(0o600)
        for path in pending.iterdir():
            sync(path)
        sync(pending)
        pending.rename(final)
        sync(root)
        return final
    except BaseException:
        shutil.rmtree(pending, ignore_errors=True)
        raise


def rollback_compatible(directory: Path, snapshot: Path) -> bool:
    # Conservative: no automatic image rollback across ANY schema change.
    current = directory / "app.db"
    checked_database(current)
    with closing(connect_readonly(current)) as db:
        if db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            return False
    return schema_fingerprint(current) == json.loads((snapshot / "metadata.json").read_text())["schema_fingerprint"]


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if len(sys.argv) == 5 and sys.argv[1] == "backup":
            print(backup_release(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
        elif len(sys.argv) == 4 and sys.argv[1] == "compatible":
            raise SystemExit(0 if rollback_compatible(Path(sys.argv[2]), Path(sys.argv[3])) else 1)
        else:
            raise SystemExit("Usage: backup_release.py backup DIR IMAGE SHA | compatible DIR SNAPSHOT")
    except Exception as exc:
        # Never output credential values, SQL or database contents.
        print("Release backup/compatibility failed: " + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
