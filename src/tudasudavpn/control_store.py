"""Transactional central node registry and encrypted desired snapshots."""

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Connection, Engine

from tudasudavpn.node_metrics import NodeMetrics
from tudasudavpn.vpn import Credential

metadata = sa.MetaData()
nodes = sa.Table(
    "vpn_nodes", metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("token_digest", sa.LargeBinary(32), nullable=True, unique=True),
    sa.Column("desired_revision", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("applied_revision", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("snapshot", sa.LargeBinary()),
    sa.Column("last_seen", sa.DateTime(timezone=True)),
    sa.Column("last_ack_at", sa.DateTime(timezone=True)),
    sa.Column("metrics", JSONB()),
    sa.Column("metrics_received_at", sa.DateTime(timezone=True)),
    sa.Column("test_fulfillment", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("label", sa.String(80)),
    sa.Column("capacity", sa.Integer()),
    sa.Column("maintenance", sa.Boolean(), nullable=False, server_default=sa.false()),
    sa.Column("admin_revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.CheckConstraint("capacity > 0", name="ck_node_capacity"),
    sa.CheckConstraint(
        "(metrics IS NULL) = (metrics_received_at IS NULL)", name="ck_node_metrics_pair",
    ),
    sa.CheckConstraint("admin_revision > 0", name="ck_node_admin_revision"),
    sa.CheckConstraint("desired_revision >= 0", name="ck_node_desired"),
    sa.CheckConstraint(
        "applied_revision >= 0 AND applied_revision <= desired_revision",
        name="ck_node_applied",
    ),
    sa.CheckConstraint(
        "(desired_revision = 0 AND snapshot IS NULL) OR "
        "(desired_revision > 0 AND snapshot IS NOT NULL)",
        name="ck_node_snapshot",
    ),
)
events = sa.Table(
    "node_events", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("node_id", sa.Uuid(), sa.ForeignKey("vpn_nodes.id"), nullable=False),
    sa.Column("action", sa.Text(), nullable=False),
    sa.Column("revision", sa.BigInteger(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
              nullable=False),
)
sa.Index("ix_node_events_node_id", events.c.node_id)


settings_events = sa.Table(
    "node_settings_events", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("node_id", sa.ForeignKey(nodes.c.id), nullable=False),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("revision", sa.BigInteger(), nullable=False),
    sa.Column("details", JSONB(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.UniqueConstraint("node_id", "revision", name="uq_node_settings_revision"),
)
sa.Index("ix_node_settings_node", settings_events.c.node_id)


class Unauthorized(Exception):
    pass


class RevisionConflict(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    revision: int
    credentials: tuple[Credential, ...] = field(repr=False)


@dataclass(frozen=True)
class Registration:
    node_id: UUID
    token: str = field(repr=False)


def digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


class ControlStore:
    def __init__(self, engine: Engine, cipher: Fernet):
        self.engine = engine
        self.cipher = cipher

    def _audit(self, db: Connection, node_id: UUID, action: str, revision: int) -> None:
        db.execute(events.insert().values(node_id=node_id, action=action, revision=revision))

    def register(self, *, test_fulfillment: bool = False) -> Registration:
        reg = Registration(uuid4(), secrets.token_urlsafe(32))
        with self.engine.begin() as db:
            db.execute(nodes.insert().values(
                id=reg.node_id, token_digest=digest(reg.token), test_fulfillment=test_fulfillment,
            ))
            self._audit(db, reg.node_id, "register", 0)
        return reg

    def _locked(self, db: Connection, node_id: UUID):
        return db.execute(
            sa.select(nodes).where(nodes.c.id == node_id).with_for_update()
        ).mappings().one_or_none()

    def _authenticate(self, db: Connection, node_id: UUID, token: str):
        row = self._locked(db, node_id)
        stored = bytes(row["token_digest"]) if row and row["token_digest"] else bytes(32)
        valid = hmac.compare_digest(stored, digest(token))
        if not row or row["token_digest"] is None or not valid:
            raise Unauthorized
        return row

    def rotate_token(self, node_id: UUID) -> Registration:
        reg = Registration(node_id, secrets.token_urlsafe(32))
        with self.engine.begin() as db:
            row = self._locked(db, node_id)
            if row is None:
                raise KeyError("Unknown node")
            db.execute(nodes.update().where(nodes.c.id == node_id).values(
                token_digest=digest(reg.token), metrics=sa.null(), metrics_received_at=None,
            ))
            self._audit(db, node_id, "rotate_token", row["desired_revision"])
        return reg

    def revoke_token(self, node_id: UUID) -> None:
        with self.engine.begin() as db:
            row = self._locked(db, node_id)
            if row is None:
                raise KeyError("Unknown node")
            if row["token_digest"] is not None:
                db.execute(nodes.update().where(nodes.c.id == node_id).values(
                    token_digest=None, metrics=sa.null(), metrics_received_at=None,
                ))
                self._audit(db, node_id, "revoke_token", row["desired_revision"])

    def locked_snapshot(self, db: Connection, node_id: UUID):
        row = self._locked(db, node_id)
        if row is None:
            raise KeyError("Unknown node")
        credentials = ()
        if row["snapshot"] is not None:
            credentials = self._decode(
                node_id, row["desired_revision"], row["snapshot"],
            ).credentials
        return row, credentials

    def publish(
        self, node_id: UUID, expected_revision: int, credentials: tuple[Credential, ...]
    ) -> int:
        with self.engine.begin() as db:
            return self.publish_in_transaction(db, node_id, expected_revision, credentials)

    def publish_in_transaction(
        self, db: Connection, node_id: UUID, expected_revision: int,
        credentials: tuple[Credential, ...],
    ) -> int:
        """Publish atomically with the caller's durable entitlement changes."""
        if (len({c.key_id for c in credentials}) != len(credentials)
                or len({c.secret for c in credentials}) != len(credentials)):
            raise ValueError("Duplicate desired key or credential")
        desired = sorted((str(c.key_id), str(c.secret), c.expires_at) for c in credentials)
        row, previous_keys = self.locked_snapshot(db, node_id)
        if expected_revision != row["desired_revision"]:
            raise RevisionConflict
        if row["snapshot"] is not None:
            previous = sorted(
                (str(c.key_id), str(c.secret), c.expires_at) for c in previous_keys
            )
            if desired == previous:
                return expected_revision
        revision = expected_revision + 1
        payload = json.dumps({
            "node": str(node_id), "revision": revision, "keys": desired,
        }).encode()
        db.execute(nodes.update().where(nodes.c.id == node_id).values(
            desired_revision=revision, snapshot=self.cipher.encrypt(payload),
        ))
        self._audit(db, node_id, "publish", revision)
        return revision

    def _decode(self, node_id: UUID, revision: int, encrypted: bytes) -> Snapshot:
        payload = json.loads(self.cipher.decrypt(bytes(encrypted)))
        if payload["node"] != str(node_id) or payload["revision"] != revision:
            raise ValueError("Snapshot identity mismatch")
        return Snapshot(revision, tuple(
            Credential(UUID(k), UUID(s), expires) for k, s, expires in payload["keys"]
        ))

    def fetch(self, node_id: UUID, token: str) -> Snapshot | None:
        with self.engine.begin() as db:
            row = self._authenticate(db, node_id, token)
            db.execute(nodes.update().where(nodes.c.id == node_id).values(last_seen=sa.func.now()))
            if row["snapshot"] is None:
                return None
            return self._decode(node_id, row["desired_revision"], row["snapshot"])

    def record_metrics(self, node_id: UUID, token: str, sample: NodeMetrics) -> None:
        with self.engine.begin() as db:
            self._authenticate(db, node_id, token)
            # Receiving telemetry is not an acknowledgment or a desired-state heartbeat.
            db.execute(nodes.update().where(nodes.c.id == node_id).values(
                metrics=sample.model_dump(mode="json"),
                metrics_received_at=sa.func.clock_timestamp(),
            ))

    def acknowledge(self, node_id: UUID, token: str, revision: int) -> None:
        with self.engine.begin() as db:
            row = self._authenticate(db, node_id, token)
            if not 1 <= revision <= row["desired_revision"]:
                raise RevisionConflict
            values = {"last_seen": sa.func.now()}
            if revision >= row["applied_revision"]:
                values.update(applied_revision=revision, last_ack_at=sa.func.now())
            db.execute(nodes.update().where(nodes.c.id == node_id).values(**values))
            if revision > row["applied_revision"]:
                self._audit(db, node_id, "acknowledge", revision)
