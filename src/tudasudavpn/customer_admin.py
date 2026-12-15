"""Customer administration: read models and transactional access revocation."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import metadata, subscriptions, users
from tudasudavpn.control_store import ControlStore, nodes
from tudasudavpn.fulfillment import assignments
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders, outbox

access_events = sa.Table(
    "customer_access_events", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("action", sa.String(16), nullable=False),
    sa.Column("access_revision", sa.BigInteger(), nullable=False),
    sa.Column("node_id", sa.Uuid()),
    sa.Column("node_revision", sa.BigInteger()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.UniqueConstraint("user_id", "access_revision", name="uq_customer_access_revision"),
)
sa.Index("ix_customer_access_user", access_events.c.user_id, access_events.c.id)


class AccessConflict(Exception):
    """Stale action or access not managed by the control plane."""


@dataclass(frozen=True)
class Customer:
    id: int
    registered_at: datetime
    blocked: bool
    access_revision: int


@dataclass(frozen=True)
class CustomerCard:
    customer: Customer
    plan_name: str | None
    expires_at: datetime | None
    revoked: bool
    assigned: bool
    recent_orders: tuple
    pending_revocation: bool
    pending_fulfillment: int
    pending_manual: int


class CustomerAdmin:
    def __init__(self, engine: AsyncEngine, control_cipher: Fernet | None = None):
        self.engine = engine
        self.control = ControlStore(engine.sync_engine, control_cipher) if control_cipher else None

    async def list_users(self, offset: int, limit: int) -> list[Customer]:
        if not 0 <= offset <= 10**10 or not 1 <= limit <= 100:
            raise ValueError("Invalid page")
        query = sa.select(
            users.c.id, users.c.registered_at, users.c.blocked, users.c.access_revision,
        ).order_by(users.c.id.desc()).offset(offset).limit(limit)
        async with self.engine.connect() as db:
            return [Customer(*row) for row in await db.execute(query)]

    async def card(self, user_id: int) -> CustomerCard | None:
        async with self.engine.connect() as db:
            row = (await db.execute(sa.select(
                users.c.id, users.c.registered_at, users.c.blocked, users.c.access_revision,
            ).where(users.c.id == user_id))).one_or_none()
            if row is None:
                return None
            sub = (await db.execute(sa.select(
                subscriptions.c.plan_name, subscriptions.c.expires_at, subscriptions.c.revoked_at,
            ).where(subscriptions.c.user_id == user_id))).one_or_none()
            assigned = await db.scalar(sa.select(sa.exists(
                sa.select(1).select_from(assignments).where(assignments.c.user_id == user_id)
            )))
            recent = (await db.execute(sa.select(
                orders.c.plan_name, orders.c.amount_kopecks, orders.c.status, orders.c.created_at,
                orders.c.refunded_kopecks, outbox.c.review_reason, outbox.c.refund_reconciled_at,
                (outbox.c.refund_node_revision.is_not(None) & sa.or_(
                    nodes.c.id.is_(None), nodes.c.applied_revision < outbox.c.refund_node_revision,
                )).label("refund_pending_ack"),
            ).select_from(
                orders.outerjoin(outbox).outerjoin(nodes, outbox.c.refund_node_id == nodes.c.id),
            ).where(orders.c.user_id == user_id).order_by(
                orders.c.created_at.desc(), orders.c.id.desc(),
            ).limit(5))).all()
            waiting = await db.scalar(sa.select(sa.func.count()).select_from(
                orders.join(outbox),
            ).where(orders.c.user_id == user_id, sa.or_(
                sa.and_(orders.c.refunded_kopecks == 0, outbox.c.processed_at.is_(None)),
                sa.and_(orders.c.refunded_kopecks > 0, sa.or_(
                    outbox.c.refund_reconciled_at.is_(None), outbox.c.review_reason.is_not(None),
                )),
            )))
            manual = await db.scalar(sa.select(sa.func.count()).select_from(grants).where(
                grants.c.user_id == user_id, grants.c.confirmed_at.is_not(None),
                grants.c.processed_at.is_(None),
            ))
            pending = await db.scalar(sa.select(sa.exists(
                sa.select(1).select_from(access_events.outerjoin(
                    nodes, access_events.c.node_id == nodes.c.id,
                )).where(
                    access_events.c.user_id == user_id,
                    access_events.c.node_revision.is_not(None),
                    sa.or_(nodes.c.id.is_(None),
                           nodes.c.applied_revision < access_events.c.node_revision),
                )
            )))
        return CustomerCard(
            Customer(*row), sub.plan_name if sub else None, sub.expires_at if sub else None,
            bool(sub and sub.revoked_at), bool(assigned), tuple(recent),
            bool(pending), int(waiting or 0), int(manual or 0),
        )

    async def change(
        self, actor_id: int, user_id: int, revision: int, action: str,
    ) -> int:
        if action not in {"block", "unblock", "revoke"}:
            raise ValueError("Unknown access action")
        async with self.engine.begin() as db:
            return await db.run_sync(self._change, actor_id, user_id, revision, action)

    def _change(self, db, actor_id: int, user_id: int, revision: int, action: str) -> int:
        customer = db.execute(sa.select(users).where(
            users.c.id == user_id,
        ).with_for_update()).mappings().one_or_none()
        if customer is None or customer["access_revision"] != revision:
            raise AccessConflict("Customer changed")
        if action == "unblock" and not customer["blocked"]:
            return revision
        if action == "block" and customer["blocked"]:
            return revision
        node_id: UUID | None = None
        node_revision: int | None = None
        if action != "unblock":
            sub = db.execute(sa.select(subscriptions).where(
                subscriptions.c.user_id == user_id,
            ).with_for_update()).mappings().one_or_none()
            assignment = db.execute(sa.select(assignments).where(
                assignments.c.user_id == user_id,
            )).mappings().one_or_none()
            if assignment is not None:
                if self.control is None:
                    raise AccessConflict("Control-plane key is unavailable")
                node_id = assignment["node_id"]
                node, keys = self.control.locked_snapshot(db, node_id)
                # The snapshot and database changes commit together. Never remove unrelated keys.
                target = tuple(key for key in keys if key.key_id != assignment["key_id"])
                node_revision = self.control.publish_in_transaction(
                    db, node_id, node["desired_revision"], target,
                )
                db.execute(assignments.delete().where(assignments.c.user_id == user_id))
            elif sub is not None and sub["encrypted_config"] is not None:
                # An imported/legacy configuration cannot be revoked through this registry.
                raise AccessConflict("Unmanaged configuration requires operator review")
            if sub is not None:
                db.execute(subscriptions.update().where(
                    subscriptions.c.user_id == user_id,
                ).values(revoked_at=sa.func.coalesce(
                    subscriptions.c.revoked_at, sa.func.now(),
                ), encrypted_config=None))
        new_revision = revision + 1
        values = {"access_revision": new_revision}
        if action in {"block", "revoke"}:
            values["access_epoch"] = users.c.access_epoch + 1
        if action != "revoke":
            values["blocked"] = action == "block"
        db.execute(users.update().where(users.c.id == user_id).values(**values))
        db.execute(access_events.insert().values(
            user_id=user_id, actor_id=actor_id, action=action,
            access_revision=new_revision, node_id=node_id, node_revision=node_revision,
        ))
        return new_revision
