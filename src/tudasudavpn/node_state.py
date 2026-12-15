"""Local durable desired state. One agent process per dedicated inbound."""

import json
import sqlite3
from pathlib import Path
from uuid import UUID

from tudasudavpn.vpn import Credential, NodeBackend, reconcile


class NodeState:
    def __init__(self, path: Path):
        self.path = path
        # The state contains secrets. Deployment must also restrict the parent directory.
        path.touch(mode=0o600, exist_ok=True)
        if path.stat().st_mode & 0o077:
            raise PermissionError("Node state must not be accessible to group or others")
        with sqlite3.connect(path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS desired "
                "(slot INTEGER PRIMARY KEY CHECK(slot = 1), revision INTEGER NOT NULL, "
                "payload TEXT NOT NULL)"
            )

    def save(self, revision: int, desired: tuple[Credential, ...]) -> bool:
        if revision < 1:
            raise ValueError("Revision must be positive")
        if (len({c.key_id for c in desired}) != len(desired)
                or len({c.secret for c in desired}) != len(desired)):
            raise ValueError("Duplicate desired key or credential")
        payload = json.dumps(sorted((str(c.key_id), str(c.secret)) for c in desired))
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision, payload FROM desired WHERE slot=1").fetchone()
            if row:
                if revision < row[0]:
                    return False
                if revision == row[0]:
                    if payload != row[1]:
                        raise ValueError("Conflicting desired state revision")
                    return True
            db.execute(
                "INSERT INTO desired VALUES (1, ?, ?) "
                "ON CONFLICT(slot) DO UPDATE SET revision=excluded.revision, "
                "payload=excluded.payload", (revision, payload),
            )
        return True

    def apply(self, backend: NodeBackend) -> int | None:
        # Hold a single-writer SQLite lock over application: no older snapshot can
        # race with a newer saved revision. On failure, desired state remains durable.
        with sqlite3.connect(self.path, timeout=60) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision, payload FROM desired WHERE slot=1").fetchone()
            if row is None:
                return None  # Uninitialized state must never revoke existing users.
            desired = tuple(Credential(UUID(k), UUID(s)) for k, s in json.loads(row[1]))
            reconcile(backend, desired)
            return int(row[0])
