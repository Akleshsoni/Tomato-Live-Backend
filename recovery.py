"""Optional single-writer snapshots. PostgreSQL is a recovery destination, not the request database."""

import asyncio
import base64
import hashlib
import logging
import os
import sqlite3
import tempfile
import time
import zlib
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
        self.last_attempt_failed = False
        self.verified_revision = None
        self.last_verified = None
        self.lock = asyncio.Lock()

    @property
    def state(self):
        if self.last_attempt_failed:
            return "error"
        if not self.revision:
            return "pending"
        return "verified" if self.verified_revision == self.revision else "saved"

    def connect(self):
        import psycopg

        local = urlparse(self.url).hostname in ("localhost", "127.0.0.1", "::1")
        return psycopg.connect(
            self.url,
            connect_timeout=6,
            sslmode="disable" if local else "verify-full",
            **({} if local else {"sslrootcert": "system"}),
        )

    def read_remote(self, *, dry_run=False):
        with self.connect() as pg, pg.transaction(force_rollback=dry_run):
            pg.execute("SET LOCAL lock_timeout = '4s'")
            pg.execute("SET LOCAL statement_timeout = '15s'")
            pg.execute("""CREATE TABLE IF NOT EXISTS tomato_checkpoint (
               id INTEGER PRIMARY KEY CHECK(id=1),revision BIGINT NOT NULL, payload BYTEA NOT NULL,
               saved_at TIMESTAMPTZ DEFAULT NOW())""")
            pg.execute("ALTER TABLE tomato_checkpoint ENABLE ROW LEVEL SECURITY")
            if dry_run:
                # Plan the two write paths without changing existing rows or running triggers.
                pg.execute(
                    "EXPLAIN INSERT INTO tomato_checkpoint VALUES(1, 1, ''::bytea, now())"
                )
                pg.execute(
                    "EXPLAIN UPDATE tomato_checkpoint SET revision=revision+1, payload=''::bytea, saved_at=now() WHERE id=1"
                )
            return pg.execute(
                "SELECT revision,payload,extract(epoch from saved_at) FROM tomato_checkpoint WHERE id=1"
            ).fetchone()

    def decode(self, encrypted):
        data = self.cipher.decrypt(bytes(encrypted))
        # v1.4 checkpoints contain SQLite directly. New checkpoints compress before encryption.
        if data.startswith(b"TZ1"):
            inflater = zlib.decompressobj()
            data = inflater.decompress(data[3:], MAX_BYTES + 1)
            if not inflater.eof or inflater.unused_data or len(data) > MAX_BYTES:
                raise RuntimeError("Invalid compressed snapshot")
        if not data.startswith(b"SQLite format 3\0"):
            raise RuntimeError("Invalid recovery snapshot")
        return data

    def validate(self, raw, *, install):
        with tempfile.TemporaryDirectory(dir=self.path.parent) as folder:
            file = Path(folder) / "restore.db"
            file.write_bytes(raw)
            with closing(sqlite3.connect(file)) as src:
                if (
                    src.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or src.execute("PRAGMA foreign_key_check").fetchone()
                ):
                    raise RuntimeError("Invalid recovery snapshot")
                for table in (
                    "orders",
                    "jobs",
                    "actors",
                    "payments",
                    "offers",
                    "history",
                ):
                    src.execute(f"SELECT 1 FROM {table} LIMIT 1")
            if install and not self.path.exists():
                os.replace(file, self.path)

    def restore(self):
        row = self.read_remote()
        if row:
            revision, encrypted, saved = row
            self.validate(self.decode(encrypted), install=True)
            self.revision = revision
            self.last_success = float(saved)
            self.last_verified = time.time()
            self.verified_revision = revision

    def save(self, verify=False):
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
        if len(raw) > MAX_BYTES:
            raise RuntimeError("Checkpoint size limit reached")
        encrypted = self.cipher.encrypt(b"TZ1" + zlib.compress(raw, level=3))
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
        if verify:
            row = self.read_remote()
            if not row or row[0] != self.revision or bytes(row[1]) != encrypted:
                raise RuntimeError("Checkpoint verification mismatch")
            self.validate(self.decode(row[1]), install=False)
            self.last_verified = time.time()
            self.verified_revision = self.revision
        return {
            "revision": self.revision,
            "sqlite_bytes": len(raw),
            "stored_bytes": len(encrypted),
            "verified": verify,
        }

    async def checkpoint(self, *, verify=False):
        # The timer and any operator verification share the same write sequence.
        async with self.lock:
            try:
                result = await asyncio.to_thread(
                    self.save,
                    verify or self.last_verified is None or self.last_attempt_failed,
                )
            except Exception:
                self.failures += 1
                self.last_attempt_failed = True
                raise
            self.last_attempt_failed = False
            return result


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
            await asyncio.wait_for(
                stop.wait(), 3 if last_changes == -1 and not instance.failures else 30
            )
        except TimeoutError:
            pass
        changes = db.total_changes
        if changes != last_changes or instance.last_attempt_failed:
            try:
                await instance.checkpoint(verify=last_changes == -1)
                last_changes = changes
            except Exception as error:  # noqa: BLE001 - keep retries alive
                log.warning("Checkpoint failed (%s)", type(error).__name__)
        if stop.is_set():
            break
