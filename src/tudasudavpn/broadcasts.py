"""Opt-in broadcasts with a frozen audience and durable delivery accounting."""

from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import active_subscription, metadata, subscriptions, users

SEGMENTS = {"all": "Все подписавшиеся на новости", "active": "С активной подпиской",
            "inactive": "Без активной подписки"}
campaigns = sa.Table(
    "broadcast_campaigns", metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("request_key", sa.String(64), nullable=False, unique=True),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("segment", sa.String(16), nullable=False),
    sa.Column("body", sa.Text(), nullable=False),
    sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("confirmed_at", sa.DateTime(timezone=True)),
    sa.Column("finished_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint("segment IN ('all','active','inactive')", name="ck_broadcast_segment"),
    sa.CheckConstraint(
        "status IN ('draft','queued','canceled','complete')", name="ck_broadcast_status",
    ),
)
sa.Index("ix_broadcast_actor", campaigns.c.actor_id, campaigns.c.created_at)
recipients = sa.Table(
    "broadcast_recipients", metadata,
    sa.Column("campaign_id", sa.ForeignKey(campaigns.c.id), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
    sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("attempts >= 0", name="ck_broadcast_attempts"),
    sa.CheckConstraint(
        "status IN ('pending','sending','sent','failed','skipped','unknown')",
        name="ck_broadcast_recipient_status",
    ),
)
sa.Index("ix_broadcast_recipient_due", recipients.c.status, recipients.c.next_attempt)
sa.Index("ix_broadcast_recipient_user", recipients.c.user_id)


class BroadcastConflict(Exception):
    pass


def audience(segment: str):
    if segment not in SEGMENTS:
        raise ValueError("Invalid audience")
    query = sa.select(users.c.id).where(users.c.broadcast_opt_in, ~users.c.blocked)
    active = sa.exists(sa.select(1).select_from(subscriptions).where(
        subscriptions.c.user_id == users.c.id, active_subscription(),
    )).correlate(users)
    if segment == "active":
        query = query.where(active)
    elif segment == "inactive":
        query = query.where(~active)
    return query


class Broadcasts:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def consent(self, user_id: int, enabled: bool) -> None:
        async with self.engine.begin() as db:
            await db.execute(insert(users).values(
                id=user_id, broadcast_opt_in=enabled,
            ).on_conflict_do_update(index_elements=[users.c.id], set_={
                "broadcast_opt_in": enabled,
            }))
            if not enabled:
                await db.execute(recipients.update().where(
                    recipients.c.user_id == user_id, recipients.c.status == "pending",
                ).values(status="skipped"))

    async def draft(
        self, actor: int, message_id: int, segment: str, body: str, *,
        db: AsyncConnection | None = None,
    ) -> UUID:
        body = body.strip()
        if segment not in SEGMENTS or not body or len(body.encode("utf-16-le")) > 6800:
            raise ValueError("Invalid broadcast")
        request_key = f"{actor}:{message_id}"
        if db is None:
            async with self.engine.begin() as connection:
                return await self.draft(actor, message_id, segment, body, db=connection)
        result = await db.execute(insert(campaigns).values(
            id=uuid4(), request_key=request_key, actor_id=actor, segment=segment, body=body,
        ).on_conflict_do_nothing(index_elements=[campaigns.c.request_key])
            .returning(campaigns.c.id))
        campaign_id = result.scalar_one_or_none()
        if campaign_id is not None:
            selected = audience(segment).subquery()
            await db.execute(recipients.insert().from_select(
                ["campaign_id", "user_id"],
                sa.select(sa.literal(campaign_id, type_=sa.Uuid()), selected.c.id),
            ))
            return campaign_id
        row = (await db.execute(sa.select(campaigns).where(
            campaigns.c.request_key == request_key,
        ))).mappings().one()
        if row["segment"] != segment or row["body"] != body:
            raise BroadcastConflict
        return row["id"]

    async def card(self, actor: int, campaign_id: UUID):
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(campaigns).where(
                campaigns.c.id == campaign_id, campaigns.c.actor_id == actor,
            ).with_for_update())).mappings().one_or_none()
            if row is None:
                raise BroadcastConflict
            counts = dict((await db.execute(sa.select(
                recipients.c.status, sa.func.count(),
            ).where(recipients.c.campaign_id == campaign_id)
                .group_by(recipients.c.status))).all())
            return row, counts

    async def recent(self, actor: int):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(
                campaigns.c.id, campaigns.c.segment, campaigns.c.status,
            ).where(campaigns.c.actor_id == actor).order_by(
                campaigns.c.created_at.desc(), campaigns.c.id.desc(),
            ).limit(10))).all()

    async def change(self, actor: int, campaign_id: UUID, action: str) -> None:
        if action not in {"confirm", "cancel"}:
            raise ValueError
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(campaigns).where(
                campaigns.c.id == campaign_id, campaigns.c.actor_id == actor,
            ).with_for_update())).mappings().one_or_none()
            if row is None:
                raise BroadcastConflict
            if action == "confirm":
                if row["status"] in {"queued", "complete"}:
                    return
                now = await db.scalar(sa.select(sa.func.clock_timestamp()))
                if row["status"] != "draft" or row["created_at"] < now - timedelta(minutes=10):
                    raise BroadcastConflict
                await db.execute(campaigns.update().where(campaigns.c.id == campaign_id).values(
                    status="queued", confirmed_at=now,
                ))
            elif row["status"] in {"draft", "queued"}:
                await db.execute(campaigns.update().where(campaigns.c.id == campaign_id).values(
                    status="canceled", finished_at=sa.func.now(),
                ))
                await db.execute(recipients.update().where(
                    recipients.c.campaign_id == campaign_id, recipients.c.status == "pending",
                ).values(status="skipped"))
            elif row["status"] != "canceled":
                raise BroadcastConflict
