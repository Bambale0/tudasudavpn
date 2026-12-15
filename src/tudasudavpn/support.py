"""Private customer support inbox and audited replies."""

import re

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from tudasudavpn.bot_store import metadata, users

tickets = sa.Table(
    "support_tickets", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("title", sa.String(100), nullable=False),
    sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("closed_at", sa.DateTime(timezone=True)),
    sa.Column("closed_by", sa.BigInteger()),
)
sa.Index("ix_support_user_recent", tickets.c.user_id, tickets.c.updated_at, tickets.c.id)
sa.Index("ix_support_open_recent", tickets.c.updated_at, tickets.c.id,
         postgresql_where=tickets.c.closed_at.is_(None))
sa.Index("uq_support_open_user", tickets.c.user_id, unique=True,
         postgresql_where=tickets.c.closed_at.is_(None))
messages = sa.Table(
    "support_messages", metadata,
    sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
    sa.Column("ticket_id", sa.ForeignKey(tickets.c.id), nullable=False),
    sa.Column("actor_id", sa.BigInteger(), nullable=False),
    sa.Column("source_message_id", sa.BigInteger(), nullable=False),
    sa.Column("kind", sa.String(16), nullable=False),
    sa.Column("body", sa.Text(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.UniqueConstraint("actor_id", "source_message_id", name="uq_support_message_request"),
    sa.CheckConstraint("kind IN ('initial','customer','admin')", name="ck_support_message_kind"),
)
sa.Index("ix_support_messages_ticket", messages.c.ticket_id, messages.c.id)


class TicketConflict(Exception):
    """Unknown ticket, invalid request or stale revision."""


def ticket_text(value: str, *, length: int, multiline: bool = True) -> str:
    value = value.strip()
    if (not 1 <= len(value) <= length
            or any(not c.isprintable() and not (multiline and c == "\n") for c in value)
            or re.search(r"(?:vless|vmess|trojan|ss)://|\b[0-9]{6,}:[\w-]{25,}", value, re.I)):
        raise TicketConflict
    return value


class Support:
    def __init__(self, engine: AsyncEngine):
        self.engine = engine

    async def list_tickets(self, user_id: int | None, offset: int, limit: int):
        condition = (tickets.c.closed_at.is_(None) if user_id is None
                     else tickets.c.user_id == user_id)
        async with self.engine.connect() as db:
            return (await db.execute(sa.select(tickets).where(condition).order_by(
                tickets.c.updated_at.desc(), tickets.c.id.desc(),
            ).offset(offset).limit(limit))).mappings().all()

    async def card(self, ticket_id: int, user_id: int | None, offset: int, limit: int):
        async with self.engine.connect() as db:
            condition = tickets.c.id == ticket_id
            if user_id is not None:
                condition = sa.and_(condition, tickets.c.user_id == user_id)
            ticket = (await db.execute(sa.select(tickets).where(
                condition,
            ))).mappings().one_or_none()
            if ticket is None:
                raise TicketConflict
            entries = (await db.execute(sa.select(messages).where(
                messages.c.ticket_id == ticket_id,
            ).order_by(messages.c.id.desc()).offset(offset).limit(limit))).mappings().all()
            return ticket, entries

    async def _prior(self, db, actor: int, source_message: int):
        return (await db.execute(sa.select(messages).where(
            messages.c.actor_id == actor, messages.c.source_message_id == source_message,
        ))).mappings().one_or_none()

    async def open(
        self, user_id: int, source_message: int, title: str, body: str, *,
        db: AsyncConnection | None = None,
    ) -> int:
        title = ticket_text(title, length=100, multiline=False)
        body = ticket_text(body, length=1000)
        if db is None:
            async with self.engine.begin() as connection:
                return await self.open(user_id, source_message, title, body, db=connection)
        locked = await db.scalar(sa.select(users.c.id).where(
            users.c.id == user_id,
        ).with_for_update())
        if locked is None:
            raise TicketConflict
        prior = await self._prior(db, user_id, source_message)
        if prior is not None:
            saved_title = await db.scalar(sa.select(tickets.c.title).where(
                tickets.c.id == prior["ticket_id"],
            ))
            if prior["kind"] != "initial" or prior["body"] != body or saved_title != title:
                raise TicketConflict
            return prior["ticket_id"]
        if await db.scalar(sa.select(sa.exists(sa.select(1).where(
            tickets.c.user_id == user_id, tickets.c.closed_at.is_(None),
        )))):
            raise TicketConflict
        ticket_id = (await db.execute(tickets.insert().values(
            user_id=user_id, title=title,
        ).returning(tickets.c.id))).scalar_one()
        await db.execute(messages.insert().values(
            ticket_id=ticket_id, actor_id=user_id, source_message_id=source_message,
            kind="initial", body=body,
        ))
        return ticket_id

    async def reply(
        self, actor: int, source_message: int, ticket_id: int, revision: int, body: str,
        *, admin: bool, db: AsyncConnection | None = None,
    ) -> None:
        body = ticket_text(body, length=1000)
        kind = "admin" if admin else "customer"
        if db is None:
            async with self.engine.begin() as connection:
                return await self.reply(
                    actor, source_message, ticket_id, revision, body, admin=admin, db=connection,
                )
        ticket = await self._locked_ticket(db, actor, ticket_id, admin)
        prior = await self._prior(db, actor, source_message)
        if prior is not None:
            if (prior["ticket_id"], prior["kind"], prior["body"]) != (ticket_id, kind, body):
                raise TicketConflict
            return
        if ticket["closed_at"] is not None or ticket["revision"] != revision:
            raise TicketConflict
        await db.execute(messages.insert().values(
            ticket_id=ticket_id, actor_id=actor, source_message_id=source_message,
            kind=kind, body=body,
        ))
        await db.execute(tickets.update().where(tickets.c.id == ticket_id).values(
            revision=revision + 1, updated_at=sa.func.now(),
        ))

    async def _locked_ticket(self, db, actor: int, ticket_id: int, admin: bool):
        condition = tickets.c.id == ticket_id
        if not admin:
            condition = sa.and_(condition, tickets.c.user_id == actor)
        ticket = (await db.execute(sa.select(tickets).where(
            condition,
        ).with_for_update())).mappings().one_or_none()
        if ticket is None:
            raise TicketConflict
        return ticket

    async def close(self, actor: int, ticket_id: int, revision: int, *, admin: bool) -> None:
        async with self.engine.begin() as db:
            ticket = await self._locked_ticket(db, actor, ticket_id, admin)
            if ticket["closed_at"] is not None:
                return
            if ticket["revision"] != revision:
                raise TicketConflict
            await db.execute(tickets.update().where(tickets.c.id == ticket_id).values(
                revision=revision + 1, updated_at=sa.func.now(), closed_at=sa.func.now(),
                closed_by=actor,
            ))
