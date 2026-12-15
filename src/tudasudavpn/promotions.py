"""Versioned promo codes for YooKassa orders, with exact monetary terms."""

import re
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata

promotions = sa.Table(
    "payment_promotions", metadata,
    sa.Column("code", sa.String(32), primary_key=True),
    sa.Column("kind", sa.String(8), nullable=False),
    sa.Column("discount", sa.BigInteger(), nullable=False),
    sa.Column("bonus_days", sa.Integer(), nullable=False),
    sa.Column("max_orders", sa.Integer(), nullable=False),
    sa.Column("ends_at", sa.DateTime(timezone=True)),
    sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("updated_by", sa.BigInteger(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("max_orders > 0 AND bonus_days >= 0", name="ck_promotion_limits"),
    sa.CheckConstraint(
        "(kind = 'percent' AND discount BETWEEN 1 AND 99) OR "
        "(kind = 'fixed' AND discount > 0) OR "
        "(kind = 'bonus' AND discount = 0 AND bonus_days > 0)",
        name="ck_promotion_terms",
    ),
)


class PromoConflict(ValueError):
    """Unknown code, stale revision, or conflicting terms."""


def normalize_code(value: str) -> str:
    stripped = value.strip()
    if not stripped.isascii():
        raise PromoConflict
    code = stripped.upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{2,31}", code):
        raise PromoConflict
    return code


@dataclass(frozen=True)
class PromoTerms:
    kind: str
    discount: int
    bonus_days: int
    max_orders: int
    ends_at: datetime | None

    def __post_init__(self):
        if not (0 <= self.bonus_days < 2**31 and 1 <= self.max_orders < 2**31):
            raise PromoConflict
        if self.ends_at is not None and self.ends_at.utcoffset() is None:
            raise PromoConflict
        if not (
            (self.kind == "percent" and 1 <= self.discount <= 99)
            or (self.kind == "fixed" and 0 < self.discount < 2**63)
            or (self.kind == "bonus" and self.discount == 0 and self.bonus_days > 0)
        ):
            raise PromoConflict


class Promotions:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def recent(self, offset: int = 0, limit: int = 12):
        if not 0 <= offset <= 10**10 or not 1 <= limit <= 100:
            raise ValueError
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(promotions).order_by(
                promotions.c.created_at.desc(), promotions.c.code,
            ).offset(offset).limit(limit))).mappings().all()

    async def get(self, code: str):
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(promotions).where(
                promotions.c.code == normalize_code(code),
            ))).mappings().one_or_none()

    async def add(
        self, actor: int, code: str, terms: PromoTerms, *, db: AsyncConnection | None = None,
    ) -> None:
        code = normalize_code(code)
        if db is None:
            async with self.engine.begin() as connection:
                return await self.add(actor, code, terms, db=connection)
        await db.execute(insert(promotions).values(
            code=code, kind=terms.kind, discount=terms.discount,
            bonus_days=terms.bonus_days, max_orders=terms.max_orders,
            ends_at=terms.ends_at, updated_by=actor,
        ).on_conflict_do_nothing(index_elements=[promotions.c.code]))
        saved = (await db.execute(sa.select(promotions).where(
            promotions.c.code == code,
        ))).mappings().one()
        if (saved["kind"], saved["discount"], saved["bonus_days"], saved["max_orders"],
                saved["ends_at"]) != (
            terms.kind, terms.discount, terms.bonus_days, terms.max_orders, terms.ends_at,
        ):
            raise PromoConflict

    async def set_enabled(
        self, actor: int, code: str, revision: int, enabled: bool, *,
        db: AsyncConnection | None = None,
    ) -> None:
        if db is None:
            async with self.engine.begin() as connection:
                return await self.set_enabled(actor, code, revision, enabled, db=connection)
        updated = await db.execute(promotions.update().where(
            promotions.c.code == normalize_code(code), promotions.c.revision == revision,
        ).values(enabled=enabled, revision=revision + 1, updated_by=actor)
            .returning(promotions.c.code))
        if updated.scalar_one_or_none() is None:
            raise PromoConflict
