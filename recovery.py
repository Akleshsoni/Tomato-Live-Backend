"""Optional single-writer snapshots. PostgreSQL is a recovery destination, not the request database."""

import asyncio
import base64
import hashlib
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger(__name__)
MAX_BYTES = 16 * 1024 * 1024


class Vault:
    def __init__(self, path, url, secret):
        from cryptography.fernet import Fernet

        if len(secret) < 32:
            raise ValueError(
                "Use a separate random RECOVERY_KEY of at least 32 characters"
            )
        self.cipher = Fernet(
            base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
        )
        self.path = Path(path)
        self.url = url
        self.revision = 0
        self.last_success = None
        self.failures = 0

    def connect(self):
        import psycopg

        local = urlparse(self.url).hostname in ("localhost", "127.0.0.1", "::1")
        return psycopg.connect(
            self.url,
            connect_timeout=6,
            sslmode="disable" if local else "verify-full",
            **({} if local else {"sslrootcert": "system"})
        )

    def restore(self):
        with self.connect() as pg:
            pg.execute("""CREATE TABLE IF NOT EXISTS tomato_checkpoint (
               id INTEGER PRIMARY KEY CHECK(id=1),revision BIGINT NOT NULL, payload BYTEA NOT NULL,
               saved_at TIMESTAMPTZ DEFAULT NOW())""")
            row = pg.execute(
                "SELECT revision,payload,extract(epoch from saved_at) FROM tomato_checkpoint WHERE id=1"
            ).fetchone()
        if not row:
            return
        self.revision, encrypted, saved = row
        raw = self.cipher.decrypt(bytes(encrypted))
        self.last_success = float(saved)
        # Never replace a surviving database. This supports in-place process restarts.
        if self.path.exists():
            return
        with tempfile.TemporaryDirectory(dir=self.path.parent) as folder:
            file = Path(folder) / "restore.db"
            file.write_bytes(raw)
            with closing(sqlite3.connect(file)) as src:
                if (
                    src.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or src.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise RuntimeError("Invalid recovery snapshot")
                src.execute("SELECT id FROM orders LIMIT 1")
            os.replace(file, self.path)

    def save(self):
        # A dedicated connection makes WAL-consistent copies outside the API thread.
        with closing(sqlite3.connect(self.path)) as src, closing(
            sqlite3.connect(":memory:")
        ) as tmp:
            if (
                src.execute("PRAGMA page_size").fetchone()[0]
                * src.execute("PRAGMA page_count").fetchone()[0]
                > MAX_BYTES
            ):
                raise RuntimeError("Checkpoint size limit reached")
            src.backup(tmp, pages=128)
            raw = tmp.serialize()
        encrypted = self.cipher.encrypt(raw)
        with self.connect() as pg:
            row = pg.execute(
                """INSERT INTO tomato_checkpoint(id,revision,payload) VALUES(1,1,%s)
             ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,
             saved_at=now(),revision=tomato_checkpoint.revision+1
             WHERE tomato_checkpoint.revision=%s RETURNING revision""",
                (encrypted, self.revision),
            ).fetchone()
            if not row:
                raise RuntimeError("A newer checkpoint already exists")
        self.revision = row[0]
        self.last_success = time.time()


def configure():
    url = os.getenv("RECOVERY_DATABASE_URL")
    if not url:
        return None
    instance = Vault(os.getenv("DB_PATH", "tomato.db"), url, os.environ["RECOVERY_KEY"])
    try:
        instance.restore()
    except Exception:  # noqa: BLE001 - suppress connection details
        raise RuntimeError(
            "Recovery failed. Check storage and credentials before retrying."
        ) from None
    return instance


async def checkpoint_loop(db, instance, stop):
    last_changes = -1
    while True:
        try:
            await asyncio.wait_for(stop.wait(), 30)
        except TimeoutError:
            pass
        changes = db.total_changes
        if changes != last_changes:
            try:
                await asyncio.to_thread(instance.save)
                last_changes = changes
            except Exception as error:  # noqa: BLE001 - keep retries alive
                instance.failures += 1
                log.warning("Checkpoint failed (%s)", type(error).__name__)
        if stop.is_set():
            break
