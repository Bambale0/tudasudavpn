"""Private, expiring, single-use admin input sessions with compare-and-swap."""

from datetime import timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import metadata

drafts = sa.Table(
    "admin_input_drafts", metadata,
    sa.Column("actor_id", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column("id", sa.Uuid(), nullable=False, unique=True),
    sa.Column("kind", sa.String(16), nullable=False),
    sa.Column("step", sa.String(16), nullable=False),
    sa.Column("data", JSONB(), nullable=False),
    sa.Column("prompt_id", sa.BigInteger()),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.CheckConstraint(
        "kind IN ('plan_new','plan_edit','plan_rub','user_search','broadcast',"
        "'grant','node_edit','promo_new','promo_state','ref_rule','notice',"
        "'trial_rule','content','ticket_reply','customer_open','customer_reply','expense')",
        name="ck_admin_draft_kind",
    ),
)
LIFETIME = timedelta(minutes=15)


class DraftConflict(Exception):
    """The input session has expired, changed, or is no longer available."""


class AdminDrafts:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def begin(self, actor: int, kind: str, step: str, data: dict):
        async with self.engine.begin() as db:
            values = {
                "id": uuid4(), "kind": kind, "step": step, "data": data,
                "prompt_id": None, "expires_at": sa.func.now() + LIFETIME,
            }
            result = await db.execute(insert(drafts).values(
                actor_id=actor, **values,
            ).on_conflict_do_update(
                index_elements=[drafts.c.actor_id], set_=values,
            ).returning(*drafts.c))
            return result.mappings().one()

    async def prompt(self, actor: int, draft_id: UUID, step: str, prompt_id: int):
        async with self.engine.begin() as db:
            result = await db.execute(drafts.update().where(
                drafts.c.actor_id == actor, drafts.c.id == draft_id,
                drafts.c.step == step, drafts.c.prompt_id.is_(None),
                drafts.c.expires_at > sa.func.now(),
            ).values(prompt_id=prompt_id).returning(drafts.c.id))
            if result.scalar_one_or_none() is None:
                raise DraftConflict

    async def read(self, actor: int, draft_id: UUID, step: str):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(drafts).where(
                drafts.c.actor_id == actor, drafts.c.id == draft_id,
                drafts.c.step == step, drafts.c.expires_at > sa.func.now(),
            ))).mappings().one_or_none()

    async def read_reply(self, actor: int, prompt_id: int):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(drafts).where(
                drafts.c.actor_id == actor, drafts.c.prompt_id == prompt_id,
                drafts.c.expires_at > sa.func.now(),
            ))).mappings().one_or_none()

    async def advance(self, row, step: str, data: dict):
        async with self.engine.begin() as db:
            result = await db.execute(drafts.update().where(
                drafts.c.actor_id == row["actor_id"], drafts.c.id == row["id"],
                drafts.c.step == row["step"], drafts.c.prompt_id == row["prompt_id"],
                drafts.c.expires_at > sa.func.now(),
            ).values(
                step=step, data=data, prompt_id=None, expires_at=sa.func.now() + LIFETIME,
            ).returning(*drafts.c))
            updated = result.mappings().one_or_none()
            if updated is None:
                raise DraftConflict
            return updated

    async def cancel(self, actor: int, draft_id: UUID | None = None):
        query = drafts.delete().where(drafts.c.actor_id == actor)
        if draft_id is not None:
            query = query.where(drafts.c.id == draft_id)
        async with self.engine.begin() as db:
            await db.execute(query)

    async def finish(self, actor: int, draft_id: UUID, apply):
        """Apply and consume in one transaction. A lost response cannot repeat writes."""
        async with self.engine.begin() as db:
            row = (await db.execute(sa.select(drafts).where(
                drafts.c.actor_id == actor, drafts.c.id == draft_id,
                drafts.c.step == "confirm", drafts.c.expires_at > sa.func.now(),
            ).with_for_update())).mappings().one_or_none()
            if row is None:
                raise DraftConflict
            result = await apply(db, row)
            await db.execute(drafts.delete().where(drafts.c.actor_id == actor))
            return result


    async def finish_reply(self, row, apply):
        """Consume the exact reply and commit its effect atomically."""
        async with self.engine.begin() as db:
            current = (await db.execute(sa.select(drafts).where(
                drafts.c.actor_id == row["actor_id"], drafts.c.id == row["id"],
                drafts.c.step == row["step"], drafts.c.prompt_id == row["prompt_id"],
                drafts.c.expires_at > sa.func.now(),
            ).with_for_update())).mappings().one_or_none()
            if current is None:
                raise DraftConflict
            result = await apply(db, current)
            await db.execute(drafts.delete().where(drafts.c.actor_id == row["actor_id"]))
            return result
