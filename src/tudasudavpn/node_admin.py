"""Node admission configuration and control-plane health read models."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.control_store import ControlStore, nodes, settings_events
from tudasudavpn.fulfillment import assignments


class NodeConflict(Exception):
    pass


@dataclass(frozen=True)
class NodeCard:
    id: UUID
    label: str | None
    capacity: int | None
    maintenance: bool
    revision: int
    test: bool
    authorized: bool
    desired: int
    applied: int
    last_seen: datetime | None
    last_ack_at: datetime | None
    assigned: int
    active_keys: int | None = None

    def health(self, freshness: int = 120, *, now: datetime | None = None) -> str:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=freshness)
        if not self.authorized:
            return "revoked"
        if self.last_seen is None or self.last_seen < cutoff:
            return "offline"
        if self.desired == 0:
            return "uninitialized"
        if self.applied != self.desired or self.last_ack_at is None or self.last_ack_at < cutoff:
            return "sync_pending"
        return "synced"


def summary_query():
    assigned = sa.select(sa.func.count()).select_from(assignments).where(
        assignments.c.node_id == nodes.c.id,
    ).correlate(nodes).scalar_subquery()
    return sa.select(
        nodes.c.id, nodes.c.label, nodes.c.capacity, nodes.c.maintenance,
        nodes.c.admin_revision, nodes.c.test_fulfillment, nodes.c.token_digest.is_not(None),
        nodes.c.desired_revision, nodes.c.applied_revision, nodes.c.last_seen,
        nodes.c.last_ack_at, assigned,
    )


class NodeAdmin:
    def __init__(self, engine: AsyncEngine, cipher: Fernet | None = None):
        self.engine = engine
        self.control = ControlStore(engine.sync_engine, cipher) if cipher else None

    async def list_nodes(self, offset: int, limit: int) -> list[NodeCard]:
        if not 0 <= offset <= 10**10 or not 1 <= limit <= 100:
            raise ValueError("Invalid page")
        query = summary_query().order_by(nodes.c.id).offset(offset).limit(limit)
        async with self.engine.connect() as db:
            return [NodeCard(*row) for row in await db.execute(query)]

    async def card(self, node_id: UUID) -> NodeCard | None:
        async with self.engine.begin() as db:
            row = (await db.execute(summary_query().where(nodes.c.id == node_id)
                                    .with_for_update(of=nodes))).one_or_none()
            if row is None:
                return None
            active = None
            if self.control is not None:
                try:
                    _, credentials = await db.run_sync(self.control.locked_snapshot, node_id)
                    now = await db.scalar(sa.select(sa.func.clock_timestamp()))
                    active = sum(c.expires_at > now.timestamp() for c in credentials)
                except (InvalidToken, ValueError, KeyError):
                    pass
            return NodeCard(*row, active)

    async def edit(
        self, actor: int, node_id: UUID, revision: int, label: str, capacity: int | None,
    ) -> int:
        if not (1 <= len(label) <= 80 and label == label.strip() and label.isprintable()):
            raise ValueError("Invalid node label")
        if capacity is not None and (type(capacity) is not int or not 1 <= capacity <= 2147483647):
            raise ValueError("Invalid capacity")
        return await self._change(actor, node_id, revision, {"label": label, "capacity": capacity})

    async def maintenance(self, actor: int, node_id: UUID, revision: int, enabled: bool) -> int:
        if type(enabled) is not bool:
            raise ValueError("Invalid maintenance mode")
        return await self._change(actor, node_id, revision, {"maintenance": enabled})

    async def _change(self, actor: int, node_id: UUID, revision: int, values: dict) -> int:
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(
                nodes.c.admin_revision, nodes.c.label, nodes.c.capacity, nodes.c.maintenance,
            ).where(nodes.c.id == node_id).with_for_update())).mappings().one_or_none()
            if row is None or row["admin_revision"] != revision:
                raise NodeConflict
            before = {key: row[key] for key in values}
            if before == values:
                return revision
            next_revision = revision + 1
            await db.execute(nodes.update().where(nodes.c.id == node_id).values(
                **values, admin_revision=next_revision,
            ))
            await db.execute(settings_events.insert().values(
                node_id=node_id, actor_id=actor, revision=next_revision,
                details={"before": before, "after": values},
            ))
            return next_revision
