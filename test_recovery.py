"""Run offline checks for checkpoint format compatibility and damaged data."""

import secrets
import sqlite3
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from recovery import Vault


class SnapshotFormat(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "orders.db"
        self.v = Vault(self.path, "unused", secrets.token_hex())

    def test_legacy_snapshots_and_persisting_local_file(self):
        with closing(sqlite3.connect(":memory:")) as db:
            for table in ("orders", "jobs", "actors", "payments", "offers", "history"):
                db.execute(f"CREATE TABLE {table}(id TEXT)")
            db.execute("INSERT INTO orders VALUES('saved')")
            raw = db.serialize()
        row = (1, self.v.cipher.encrypt(raw), 123)
        with patch.object(self.v, "read_remote", return_value=row):
            self.v.restore()
            with closing(sqlite3.connect(self.path)) as local:
                self.assertEqual(
                    local.execute("SELECT id FROM orders").fetchone()[0], "saved"
                )
                local.execute("UPDATE orders SET id='newer'")
                local.commit()
            self.v.restore()
        with closing(sqlite3.connect(self.path)) as local:
            self.assertEqual(
                local.execute("SELECT id FROM orders").fetchone()[0], "newer"
            )

    def test_damaged_checkpoint_never_installed(self):
        for data in (b"invalid", b"TZ1" + zlib.compress(b"SQLite format 3\0")[:-1]):
            with patch.object(
                self.v,
                "read_remote",
                return_value=(1, self.v.cipher.encrypt(data), 123),
            ), self.assertRaisesRegex(RuntimeError, "Invalid"):
                self.v.restore()
            self.assertFalse(self.path.exists())
            self.assertIsNone(self.v.last_verified)


class CheckpointHealth(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_retries_read_back_and_clears_error(self):
        v = Vault("unused", "unused", secrets.token_hex())
        self.assertEqual(v.state, "pending")
        with patch.object(v, "save", side_effect=RuntimeError), self.assertRaises(
            RuntimeError
        ):
            await v.checkpoint()
        self.assertEqual(v.state, "error")
        v.revision = 1
        v.verified_revision = 1
        v.last_verified = 123
        with patch.object(v, "save", return_value={}) as save:
            await v.checkpoint()
            save.assert_called_once_with(True)
        self.assertEqual(v.failures, 1)
        self.assertEqual(v.state, "verified")
        v.revision = 2
        self.assertEqual(v.state, "saved")


class StorageProbe(unittest.TestCase):
    def test_errors_and_missing_variables_never_expose_credentials(self):
        import psycopg

        from check_storage import check_storage

        key = secrets.token_hex()
        url = "postgresql://user:" + key + "@localhost/test"
        for bad_url, bad_key in [
            (None, key),
            (url, None),
            (url, "short"),
            ("https://invalid", key),
        ]:
            self.assertFalse(check_storage(bad_url, bad_key)[0])
        for exc in (
            psycopg.OperationalError,
            psycopg.errors.InsufficientPrivilege,
            RuntimeError,
        ):
            with patch.object(Vault, "read_remote", side_effect=exc(url)):
                ok, message = check_storage(url, key)
                self.assertFalse(ok)
                self.assertNotIn(key, message)
