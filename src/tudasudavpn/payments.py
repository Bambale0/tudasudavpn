"""YooKassa RUB checkout for a separately authenticated web service."""

import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import metadata, plans, users

log = logging.getLogger(__name__)
orders = sa.Table(
    "payment_orders", metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("plan_revision", sa.BigInteger(), nullable=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
    sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
    sa.Column("status", sa.String(16), nullable=False, server_default="creating"),
    sa.Column("provider_id", sa.Uuid(), unique=True),
    sa.Column("return_url", sa.Text(), nullable=False),
    sa.Column("checkout_url", sa.Text()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("next_check", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("paid_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint("currency = 'RUB'", name="ck_order_currency"),
    sa.CheckConstraint("amount_kopecks > 0 AND duration_days > 0", name="ck_order_terms"),
    sa.CheckConstraint(
        "status IN ('creating','pending','paid','canceled','review')", name="ck_order_status",
    ),
)
sa.Index("ix_payment_orders_user_id", orders.c.user_id)
sa.Index("ix_payment_orders_plan_id", orders.c.plan_id)
sa.Index("ix_payment_orders_due", orders.c.status, orders.c.next_check)
outbox = sa.Table(
    "payment_fulfillment", metadata,
    sa.Column("order_id", sa.ForeignKey(orders.c.id), primary_key=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("processed_at", sa.DateTime(timezone=True)),
    sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("review_reason", sa.String(64)),
    sa.Column("node_revision", sa.BigInteger()),
    sa.Column("target_expires_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint(
        "(node_revision IS NULL AND target_expires_at IS NULL) OR "
        "(node_revision > 0 AND target_expires_at IS NOT NULL)",
        name="ck_fulfillment_target",
    ),
)
sa.Index("ix_fulfillment_due", outbox.c.next_attempt, outbox.c.order_id,
         postgresql_where=outbox.c.processed_at.is_(None) & outbox.c.review_reason.is_(None))


async def pending_fulfillment(engine: AsyncEngine, user_id: int) -> bool:
    query = sa.select(sa.exists(
        sa.select(1).select_from(orders.join(outbox)).where(
            orders.c.user_id == user_id, orders.c.status == "paid",
            outbox.c.processed_at.is_(None),
        )
    ))
    async with engine.connect() as db:
        return bool(await db.scalar(query))


class PaymentError(RuntimeError):
    """No provider response content or credentials in the error message."""


class OrderConflict(PaymentError):
    pass


def https_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.fragment or len(value) > 4096
            or any(c.isspace() for c in value)):
        raise ValueError("Invalid HTTPS URL")
    return value


def rub_text(amount: int) -> str:
    return f"{amount // 100}.{amount % 100:02d}"


def amount_from_provider(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,16}\.[0-9]{2}", value):
        raise ValueError
    return int(value.replace(".", ""))


@dataclass(frozen=True)
class Payment:
    id: UUID
    order_id: UUID
    amount: int
    status: str
    paid: bool
    test: bool
    refunded: int
    checkout_url: str | None = field(repr=False)


class YooKassa:
    # Production credentials are deliberately unsupported until release gates pass.
    def __init__(self, shop_id: str, secret: str, *, transport=None):
        if not shop_id or not secret.startswith("test_") or len(secret) <= 5:
            raise ValueError("YooKassa test credentials required")
        self.http = httpx.Client(
            base_url="https://api.yookassa.ru/v3",
            auth=(shop_id, secret), timeout=35, follow_redirects=False, trust_env=False,
            transport=transport,
        )

    def _request(self, method: str, path: str, **kwargs) -> Payment:
        try:
            response = self.http.request(method, path, **kwargs)
            response.raise_for_status()
            raw = response.json()
            if raw["amount"]["currency"] != "RUB":
                raise ValueError
            if type(raw["paid"]) is not bool or raw["test"] is not True:
                raise ValueError
            status = raw["status"]
            if status not in {"pending", "waiting_for_capture", "succeeded", "canceled"}:
                raise ValueError
            confirmation = raw.get("confirmation") or {}
            url = confirmation.get("confirmation_url")
            refund = raw.get("refunded_amount")
            if refund is not None and refund["currency"] != "RUB":
                raise ValueError
            return Payment(
                UUID(raw["id"]), UUID(raw["metadata"]["order_id"]),
                amount_from_provider(raw["amount"]["value"]), status, raw["paid"],
                raw["test"], amount_from_provider(refund["value"]) if refund else 0,
                https_url(url) if url else None,
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise PaymentError("YooKassa response not verified") from None

    def create(self, order) -> Payment:
        return self._request(
            "POST", "/payments", headers={"Idempotence-Key": str(order["id"])},
            json={
                "amount": {"value": rub_text(order["amount_kopecks"]), "currency": "RUB"},
                "capture": True,
                "confirmation": {"type": "redirect", "return_url": order["return_url"]},
                "description": f"VPN order {order['id']}",
                "metadata": {"order_id": str(order["id"])},
            },
        )

    def get(self, payment_id: UUID) -> Payment:
        payment = self._request("GET", f"/payments/{payment_id}")
        if payment.id != payment_id:
            raise PaymentError("Provider payment ID mismatch")
        return payment


class Billing:
    def __init__(self, engine: Engine, provider: YooKassa):
        self.engine = engine
        self.provider = provider

    def order(self, order_id: UUID):
        with self.engine.connect() as db:
            return db.execute(sa.select(orders).where(
                orders.c.id == order_id,
            )).mappings().one_or_none()

    def create_order(
        self, order_id: UUID, user_id: int, plan_id: int, revision: int, return_url: str,
    ):
        """Call only from an authenticated web service; user_id is not client input."""
        return_url = https_url(return_url)
        with self.engine.begin() as db:
            existing = db.execute(sa.select(orders).where(
                orders.c.id == order_id,
            )).mappings().one_or_none()
            if existing is None:
                plan = db.execute(sa.select(plans).where(
                    plans.c.id == plan_id,
                ).with_for_update()).mappings().one_or_none()
                if (plan is None or not plan["published"] or not plan["price_kopecks"]
                        or plan["revision"] != revision):
                    raise OrderConflict("Tariff unavailable or changed")
                customer = db.execute(sa.select(users.c.blocked).where(
                    users.c.id == user_id,
                ).with_for_update()).one_or_none()
                if customer is None or customer.blocked:
                    raise OrderConflict("Customer unavailable")
                db.execute(insert(orders).values(
                    id=order_id, user_id=user_id, plan_id=plan_id, plan_revision=revision,
                    plan_name=plan["name"], duration_days=plan["duration_days"],
                    amount_kopecks=plan["price_kopecks"], return_url=return_url,
                ).on_conflict_do_nothing(index_elements=[orders.c.id]))
                existing = db.execute(sa.select(orders).where(
                    orders.c.id == order_id,
                )).mappings().one()
            if (existing["user_id"], existing["plan_id"], existing["plan_revision"],
                    existing["return_url"]) != (user_id, plan_id, revision, return_url):
                raise OrderConflict("Order request ID conflict")
        return existing

    def apply(self, payment: Payment) -> None:
        """Only authenticated provider responses enter this method, not webhook JSON."""
        with self.engine.begin() as db:
            row = db.execute(sa.select(orders).where(
                orders.c.id == payment.order_id,
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                return
            if (payment.amount != row["amount_kopecks"] or not payment.test
                    or row["provider_id"] not in (None, payment.id)):
                raise OrderConflict("Payment does not match order")
            if row["status"] in {"paid", "canceled"}:
                # A later pending notification must not undo a terminal state.
                return
            values = {"provider_id": payment.id}
            if payment.checkout_url:
                values["checkout_url"] = payment.checkout_url
            if payment.status == "succeeded":
                if not payment.paid or payment.refunded:
                    values["status"] = "review"
                else:
                    values.update(status="paid", paid_at=sa.func.now(), checkout_url=None)
                    db.execute(insert(outbox).values(
                        order_id=row["id"],
                    ).on_conflict_do_nothing(index_elements=[outbox.c.order_id]))
            elif payment.status == "canceled":
                values.update(status="canceled", checkout_url=None)
            elif payment.status == "waiting_for_capture":
                values["status"] = "review"
            else:
                values["status"] = "pending"
            db.execute(orders.update().where(orders.c.id == row["id"]).values(**values))

    def reconcile(self, order_id: UUID):
        row = self.order(order_id)
        if row is None or row["status"] in {"paid", "canceled"}:
            return row
        if row["provider_id"]:
            payment = self.provider.get(row["provider_id"])
        else:
            # YooKassa's idempotence window is limited. Never recreate an ambiguous
            # payment beyond the conservative local retry cutoff.
            if datetime.now(timezone.utc) - row["created_at"] >= timedelta(hours=23):
                with self.engine.begin() as db:
                    db.execute(orders.update().where(
                        orders.c.id == order_id, orders.c.provider_id.is_(None),
                        orders.c.status.in_(("creating", "pending")),
                    ).values(status="review"))
                return self.order(order_id)
            payment = self.provider.create(row)
        if payment.order_id != order_id:
            raise OrderConflict("Provider order ID mismatch")
        self.apply(payment)
        return self.order(order_id)

    def verify_notification(self, payment_id: UUID) -> None:
        self.apply(self.provider.get(payment_id))

    def run_due(self, limit: int = 20) -> int:
        # Lease due work briefly, then release DB locks before network I/O.
        with self.engine.begin() as db:
            ids = db.execute(sa.select(orders.c.id).where(
                orders.c.status.in_(("creating", "pending")),
                orders.c.next_check <= sa.func.now(),
            ).order_by(orders.c.next_check, orders.c.id).limit(limit)
                .with_for_update(skip_locked=True)).scalars().all()
            if ids:
                db.execute(orders.update().where(orders.c.id.in_(ids)).values(
                    next_check=datetime.now(timezone.utc) + timedelta(minutes=5),
                ))
        for order_id in ids:
            try:
                self.reconcile(order_id)
            except Exception:
                # SQL exceptions and upstream response bodies may expose payment data.
                log.warning("Payment reconciliation failed for order %s", order_id)
        return len(ids)


def billing_from_env() -> Billing:
    if os.environ.get("YOOKASSA_TEST_ENABLED") != "1":
        raise RuntimeError("YooKassa test integration is disabled")
    engine = sa.create_engine(os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True)
    provider = YooKassa(os.environ["YOOKASSA_SHOP_ID"], os.environ["YOOKASSA_SECRET_KEY"])
    return Billing(engine, provider)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    billing = billing_from_env()
    interval = int(os.environ.get("PAYMENT_POLL_SECONDS", "15"))
    if not 1 <= interval <= 3600:
        raise ValueError("Invalid payment polling interval")
    try:
        while True:
            billing.run_due()
            time.sleep(interval)
    finally:
        billing.provider.http.close()
        billing.engine.dispose()


if __name__ == "__main__":
    main()
