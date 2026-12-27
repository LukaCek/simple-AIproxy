import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from server_deployment.backup_release import backup_release, checked_database, rollback_compatible
from release_drain import DrainMiddleware, ReleaseDrain

IMAGE = "sha256:" + "1"*64
SHA = "2"*40


class ReleaseBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root/".env").write_text("SECRET=synthetic")
        (self.root/"config.yml").write_text("providers: []")
        self.db = sqlite3.connect(self.root/"app.db")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE important (value TEXT)")
        self.db.execute("INSERT INTO important VALUES ('before')")
        self.db.commit()

    def test_wal_snapshot_permissions_and_new_data(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("INSERT INTO important VALUES ('wal')")
        self.db.commit()
        snapshot = backup_release(self.root, IMAGE, SHA)
        checked_database(snapshot/"app.db")
        with closing(sqlite3.connect(snapshot/"app.db")) as db:
            self.assertEqual(db.execute("SELECT value FROM important").fetchall(), [("before",),("wal",)])
        for p in (snapshot, snapshot.parent, *snapshot.iterdir()):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode)&0o077, 0)
        self.db.execute("INSERT INTO important VALUES ('newer')")
        self.db.commit()
        self.assertFalse(rollback_compatible(self.root,snapshot))  # production single-file mount
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.assertTrue(rollback_compatible(self.root,snapshot))
        self.assertEqual(self.db.execute("SELECT count(*) FROM important").fetchone()[0],3)
        self.db.execute("ALTER TABLE important ADD COLUMN extra TEXT")
        self.db.commit()
        self.assertFalse(rollback_compatible(self.root,snapshot))

    def test_missing_source_and_invalid_sha_refused(self):
        with self.assertRaises(ValueError):
            backup_release(self.root, IMAGE, "latest")
        (self.root/".env").unlink()
        with self.assertRaises(FileNotFoundError):
            backup_release(self.root, IMAGE, SHA)

    def test_low_disk_refused(self):
        with patch("server_deployment.backup_release.shutil.disk_usage") as disk:
            disk.return_value.free = 1
            with self.assertRaises(RuntimeError):
                backup_release(self.root, IMAGE, SHA)
        self.assertFalse(list((self.root/".release-backups").iterdir()))

    def test_corrupt_database_refused(self):
        self.db.close()
        (self.root/"app.db").write_bytes(b"not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            backup_release(self.root, IMAGE, SHA)
        root = self.root/".release-backups"
        self.assertFalse(list(root.iterdir()) if root.exists() else [])


class DrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_fence_preserves_inflight_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"gate.json"
            state = ReleaseDrain(path)
            entered, release = asyncio.Event(), asyncio.Event()
            messages=[]
            async def app(scope, receive, send):
                if scope["method"] == "POST":
                    entered.set()
                    await release.wait()
            async def send(message):
                messages.append(message)
            async def receive():
                return {"type":"http.request","body":b""}
            middleware=DrainMiddleware(app,state)
            scope={"type":"http","method":"POST"}
            task=asyncio.create_task(middleware(scope,receive,send))
            await entered.wait()
            self.assertEqual(state.active,1)
            path.write_text(json.dumps({"expires":time.time()+60}))
            await middleware(scope,receive,send)
            self.assertEqual(messages[0]["status"],503)
            self.assertIn((b"retry-after",b"30"),messages[0]["headers"])
            self.assertEqual(state.active,1)
            await middleware({"type":"http","method":"GET"},receive,send)
            release.set()
            await task
            self.assertEqual(state.active,0)
            path.write_text(json.dumps({"expires":time.time()-1}))
            self.assertFalse(state.draining())
            path.write_text("invalid")
            self.assertFalse(state.draining())

    async def test_cancelled_request_does_not_leak_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = ReleaseDrain(Path(tmp)/"gate")
            entered=asyncio.Event()
            async def app(*args):
                entered.set()
                await asyncio.Event().wait()
            middleware = DrainMiddleware(app,state)
            task=asyncio.create_task(middleware({"type":"http","method":"POST"},None,None))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(state.active,0)


if __name__ == "__main__":
    unittest.main()
