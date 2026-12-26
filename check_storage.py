"""Check storage permissions and an existing snapshot without installing or replacing it."""

import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from cryptography.fernet import InvalidToken
from dotenv import load_dotenv

from recovery import Vault


def check_storage(url, key):
    # Never print driver exceptions. They may contain connection details.
    if not url or not key or len(key) < 32:
        return (
            False,
            "Set RECOVERY_DATABASE_URL and a stable RECOVERY_KEY of at least 32 characters.",
        )
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("postgresql", "postgres") or not parsed.hostname:
            return False, "Use a PostgreSQL connection URI with a hostname."
        with tempfile.TemporaryDirectory() as folder:
            vault = Vault(Path(folder) / "unused.db", url, key)
            row = vault.read_remote(dry_run=True)
            if row:
                vault.validate(vault.decode(row[1]), install=False)
                return (
                    True,
                    "Storage accessible. Existing checkpoint decrypted and verified.",
                )
            return True, "Storage accessible. No checkpoint exists yet."
    except psycopg.errors.InsufficientPrivilege:
        return False, "Check schema permissions and ownership of the checkpoint table."
    except psycopg.OperationalError:
        return (
            False,
            "Check the endpoint, TLS trust, login, network access and database availability.",
        )
    except InvalidToken:
        return (
            False,
            "Cannot authenticate the snapshot. Check the original RECOVERY_KEY and storage pairing.",
        )
    except Exception:  # noqa: BLE001 - suppress all driver and snapshot details
        return False, "Check the database URL, table structure and snapshot integrity."


if __name__ == "__main__":
    load_dotenv(".env", interpolate=False)
    ok, message = check_storage(
        os.getenv("RECOVERY_DATABASE_URL"), os.getenv("RECOVERY_KEY")
    )
    print(message)
    raise SystemExit(0 if ok else 1)
