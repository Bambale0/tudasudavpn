"""YooKassa RUB checkout for a separately authenticated web service."""

import logging
import os
import re
import sys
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
from tudasudavpn.promotions import PromoConflict, normalize_code, promotions

# python -m must share the same metadata and classes as registry imports.
if __name__ == "__main__":
    sys.modules["tudasudavpn.payments"] = sys.modules[__name__]

log = logging.getLogger(__name__)
orders = sa.Table(
    "payment_orders", metadata,
    sa.Column("id", sa.Uuid(), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("access_epoch", sa.BigInteger(), nullable=False, server_default="1"),
    sa.Column("plan_id", sa.ForeignKey(plans.c.id), nullable=False),
    sa.Column("plan_revision", sa.BigInteger(), nullable=False),
    sa.Column("plan_name", sa.String(100), nullable=False),
    sa.Column("duration_days", sa.Integer(), nullable=False),
    sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
    sa.Column("promo_code", sa.ForeignKey(promotions.c.code)),
    sa.Column("discount_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("promo_bonus_days", sa.Integer(), nullable=False, server_default="0"),
    sa.Column("refunded_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
    sa.Column("currency", sa.String(3), nullable=False, server_default="RUB"),
    sa.Column("status", sa.String(16), nullable=False, server_default="creating"),
    sa.Column("provider_id", sa.Uuid(), unique=True),
    sa.Column("provider_name", sa.String(16), nullable=False, server_default="yookassa"),
    sa.Column("lava_payment_method", sa.String(4)),
    sa.Column("lava_monthly_offer_id", sa.Uuid()),
    sa.Column("lava_parent_order_id", sa.ForeignKey(
        "payment_orders.id", name="fk_payment_orders_lava_parent",
    )),
    sa.Column("lava_paid_seconds", sa.Integer()),
    sa.CheckConstraint(
        "lava_monthly_offer_id IS NULL OR "
        "(provider_name = 'lava_top' AND lava_payment_method IS NOT NULL "
        "AND lava_payment_method = 'CARD' "
        "AND promo_code IS NULL AND NOT provider_test)",
        name="ck_order_lava_monthly",
    ),
    sa.CheckConstraint(
        "lava_parent_order_id IS NULL OR "
        "(lava_monthly_offer_id IS NOT NULL AND lava_parent_order_id <> id)",
        name="ck_order_lava_parent",
    ),
    sa.CheckConstraint(
        "lava_paid_seconds IS NULL OR "
        "(lava_monthly_offer_id IS NOT NULL AND lava_paid_seconds BETWEEN 2332800 AND 3024000)",
        name="ck_order_lava_paid_seconds",
    ),
    sa.CheckConstraint(
        "lava_monthly_offer_id IS NULL OR status <> 'paid' OR lava_paid_seconds IS NOT NULL",
        name="ck_order_lava_paid_period",
    ),
    sa.CheckConstraint("provider_name IN ('yookassa', 'lava_top')", name="ck_order_provider"),
    sa.CheckConstraint(
        "lava_payment_method IS NULL OR "
        "(provider_name = 'lava_top' AND lava_payment_method IN ('CARD', 'SBP'))",
        name="ck_order_lava_payment_method",
    ),
    sa.Column("provider_test", sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column("provider_shop_id", sa.String(64)),
    sa.CheckConstraint("provider_test OR provider_shop_id IS NOT NULL",
                       name="ck_order_live_shop"),
    sa.Column("return_url", sa.Text(), nullable=False),
    sa.Column("checkout_url", sa.Text()),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("next_check", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("paid_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint("access_epoch >= 0", name="ck_order_access_epoch"),
    sa.CheckConstraint("currency = 'RUB'", name="ck_order_currency"),
    sa.CheckConstraint("amount_kopecks > 0 AND duration_days > 0", name="ck_order_terms"),
    sa.CheckConstraint(
        "discount_kopecks >= 0 AND promo_bonus_days >= 0 AND "
        "(promo_code IS NOT NULL OR (discount_kopecks = 0 AND promo_bonus_days = 0))",
        name="ck_order_promo_terms",
    ),
    sa.CheckConstraint(
        "refunded_kopecks BETWEEN 0 AND amount_kopecks", name="ck_order_refunded_amount",
    ),
    sa.CheckConstraint(
        "status IN ('creating','pending','paid','canceled','review')", name="ck_order_status",
    ),
)
sa.Index("ix_payment_orders_user_id", orders.c.user_id)
sa.Index("ix_payment_orders_plan_id", orders.c.plan_id)
sa.Index("ix_payment_orders_due", orders.c.status, orders.c.next_check)
sa.Index("ix_payment_orders_promo_active", orders.c.promo_code, orders.c.user_id,
         postgresql_where=sa.and_(orders.c.promo_code.is_not(None), orders.c.status != "canceled"))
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
    sa.Column("prior_expires_at", sa.DateTime(timezone=True)),
    sa.Column("prior_plan_name", sa.String(100)),
    sa.Column("target_access_revision", sa.BigInteger()),
    sa.Column("refund_reconciled_at", sa.DateTime(timezone=True)),
    sa.Column("refund_node_id", sa.Uuid()),
    sa.Column("refund_node_revision", sa.BigInteger()),
    sa.CheckConstraint(
        "(node_revision IS NULL AND target_expires_at IS NULL) OR "
        "(node_revision > 0 AND target_expires_at IS NOT NULL)",
        name="ck_fulfillment_target",
    ),
)
sa.Index("ix_fulfillment_due", outbox.c.next_attempt, outbox.c.order_id,
         postgresql_where=outbox.c.processed_at.is_(None) & outbox.c.review_reason.is_(None))
refund_observations = sa.Table(
    "payment_refund_observations", metadata,
    sa.Column("order_id", sa.ForeignKey(orders.c.id), primary_key=True),
    sa.Column("total_kopecks", sa.BigInteger(), primary_key=True, autoincrement=False),
    sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.CheckConstraint("total_kopecks > 0", name="ck_refund_observation_total"),
)


async def pending_fulfillment(engine: AsyncEngine, user_id: int) -> bool:
    query = sa.select(sa.exists(
        sa.select(1).select_from(orders.join(outbox)).where(
            orders.c.user_id == user_id, orders.c.status == "paid",
        orders.c.refunded_kopecks == 0, outbox.c.processed_at.is_(None),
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
    paid_seconds: int | None = None


@dataclass(frozen=True)
class Refund:
    payment_id: UUID
    amount: int


class YooKassa:
    def __init__(self, shop_id: str, secret: str, *, test_mode: bool = True, transport=None):
        prefix = "test_" if test_mode else "live_"
        if not 1 <= len(shop_id) <= 64 or not secret.startswith(prefix) or len(secret) <= 5:
            raise ValueError(f"YooKassa {'test' if test_mode else 'live'} credentials required")
        self.test_mode = test_mode
        self.shop_id = shop_id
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
            if type(raw["paid"]) is not bool or raw["test"] is not self.test_mode:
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

    def get_refund(self, refund_id: UUID) -> Refund:
        try:
            response = self.http.get(f"/refunds/{refund_id}")
            response.raise_for_status()
            raw = response.json()
            amount = amount_from_provider(raw["amount"]["value"])
            if (UUID(raw["id"]) != refund_id or raw["status"] != "succeeded"
                    or raw["amount"]["currency"] != "RUB" or amount <= 0):
                raise ValueError
            return Refund(UUID(raw["payment_id"]), amount)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise PaymentError("YooKassa refund not verified") from None


class Billing:
    provider_name = "yookassa"

    def __init__(self, engine: Engine, provider: YooKassa):
        self.engine = engine
        self.provider = provider
        self.test_mode = provider.test_mode if isinstance(provider, YooKassa) else True
        self.shop_id = provider.shop_id if isinstance(provider, YooKassa) else None

    def scope(self):
        shop = orders.c.provider_shop_id == self.shop_id
        if self.test_mode:
            shop = sa.or_(shop, orders.c.provider_shop_id.is_(None))
        return sa.and_(orders.c.provider_name == self.provider_name,
                       orders.c.provider_test == self.test_mode, shop)

    def matches(self, row) -> bool:
        return (row["provider_name"] == self.provider_name
                and row["provider_test"] is self.test_mode
                and (row["provider_shop_id"] == self.shop_id
                     or (self.test_mode and row["provider_shop_id"] is None)))

    def order(self, order_id: UUID):
        with self.engine.connect() as db:
            return db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(),
            )).mappings().one_or_none()

    def create_order(
        self, order_id: UUID, user_id: int, plan_id: int, revision: int, return_url: str,
        *, promo_code: str | None = None, admin_access: bool = False,
        admin_only_required: bool = False, lava_payment_method: str | None = None,
        lava_monthly_offer_id: UUID | None = None,
    ):
        """Call only with a server-authenticated customer ID."""
        return_url = https_url(return_url)
        if lava_payment_method is not None and (
            self.provider_name != "lava_top" or lava_payment_method not in ("CARD", "SBP")
        ):
            raise OrderConflict("Payment method unavailable")
        if lava_monthly_offer_id is not None and (
            self.provider_name != "lava_top" or self.test_mode or lava_payment_method != "CARD"
            or promo_code is not None or not isinstance(lava_monthly_offer_id, UUID)
        ):
            raise OrderConflict("Subscription terms unavailable")
        if promo_code is not None:
            try:
                promo_code = normalize_code(promo_code)
            except PromoConflict:
                raise OrderConflict("Promotion unavailable") from None
        with self.engine.begin() as db:
            order_query = sa.select(orders).where(orders.c.id == order_id)
            existing = db.execute(order_query).mappings().one_or_none()
            if existing is None:
                plan = db.execute(sa.select(plans).where(
                    plans.c.id == plan_id,
                ).with_for_update()).mappings().one_or_none()
                # Another request for the same order may have committed while this plan was locked.
                existing = db.execute(order_query).mappings().one_or_none()
            if existing is None:
                if (plan is None or not plan["published"] or not plan["price_kopecks"]
                        or plan["revision"] != revision
                        or (plan["admin_only"] and not admin_access)
                        or (admin_only_required and not plan["admin_only"])):
                    raise OrderConflict("Tariff unavailable or changed")
                customer = db.execute(sa.select(users.c.blocked, users.c.access_epoch).where(
                    users.c.id == user_id,
                ).with_for_update()).one_or_none()
                if customer is None or customer.blocked:
                    raise OrderConflict("Customer unavailable")
                discount, bonus_days = (0, 0) if promo_code is None else self._reserve_promo(
                    db, promo_code, user_id, plan,
                )
                db.execute(insert(orders).values(
                    id=order_id, user_id=user_id, plan_id=plan_id, plan_revision=revision,
                    access_epoch=customer.access_epoch,
                    provider_name=self.provider_name, lava_payment_method=lava_payment_method,
                    lava_monthly_offer_id=lava_monthly_offer_id,
                    provider_test=self.test_mode, provider_shop_id=self.shop_id,
                    plan_name=plan["name"], duration_days=plan["duration_days"] + bonus_days,
                    amount_kopecks=plan["price_kopecks"] - discount, return_url=return_url,
                    promo_code=promo_code, discount_kopecks=discount, promo_bonus_days=bonus_days,
                ).on_conflict_do_nothing(index_elements=[orders.c.id]))
                existing = db.execute(sa.select(orders).where(
                    orders.c.id == order_id,
                )).mappings().one()
            restricted = db.scalar(sa.select(plans.c.admin_only).where(
                plans.c.id == existing["plan_id"],
            ))
            if (restricted and not admin_access) or (admin_only_required and not restricted):
                raise OrderConflict("Tariff unavailable")
            if not self.matches(existing):
                raise OrderConflict("Order belongs to another payment mode or shop")
            if (existing["user_id"], existing["plan_id"], existing["plan_revision"],
                    existing["return_url"], existing["promo_code"],
                    existing["lava_payment_method"], existing["lava_monthly_offer_id"]) != (
                user_id, plan_id, revision, return_url, promo_code, lava_payment_method,
                lava_monthly_offer_id,
            ):
                raise OrderConflict("Order request ID conflict")
        return existing

    def _reserve_promo(self, db, code: str, user_id: int, plan) -> tuple[int, int]:
        promo = db.execute(sa.select(promotions).where(
            promotions.c.code == code, promotions.c.enabled,
            sa.or_(promotions.c.ends_at.is_(None),
                   promotions.c.ends_at > sa.func.clock_timestamp()),
        ).with_for_update()).mappings().one_or_none()
        if promo is None:
            raise OrderConflict("Promotion unavailable")
        count, own = db.execute(sa.select(
            sa.func.count(), sa.func.count().filter(orders.c.user_id == user_id),
        ).where(orders.c.promo_code == code, orders.c.status != "canceled",
                orders.c.provider_test == self.test_mode)).one()
        if own or count >= promo["max_orders"]:
            raise OrderConflict("Promotion unavailable")
        price = plan["price_kopecks"]
        discount = promo["discount"]
        if promo["kind"] == "percent":
            discount = price * discount // 100
        bonus = promo["bonus_days"]
        if discount >= price or plan["duration_days"] + bonus >= 2**31:
            raise OrderConflict("Promotion unavailable for this tariff")
        return discount, bonus

    def apply(self, payment: Payment) -> None:
        """Only authenticated provider responses enter this method, not webhook JSON."""
        with self.engine.begin() as db:
            row = db.execute(sa.select(orders).where(
                orders.c.id == payment.order_id,
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                return
            if (not self.matches(row) or payment.test is not self.test_mode
                    or payment.amount != row["amount_kopecks"]
                    or row["provider_id"] not in (None, payment.id)
                    or not 0 <= payment.refunded <= payment.amount
                    or (payment.refunded and (payment.status != "succeeded" or not payment.paid))):
                raise OrderConflict("Payment does not match order")
            monthly = row["lava_monthly_offer_id"] is not None
            successful = payment.status == "succeeded" and payment.paid
            if (payment.paid_seconds is not None and not monthly
                    or monthly and successful and (
                        type(payment.paid_seconds) is not int
                        or not 27 * 86400 <= payment.paid_seconds <= 35 * 86400
                        or row["lava_paid_seconds"] not in (None, payment.paid_seconds)
                    )):
                raise OrderConflict("Subscription period does not match order")
            if row["status"] == "canceled":
                return
            if payment.refunded > row["refunded_kopecks"]:
                db.execute(refund_observations.insert().values(
                    order_id=row["id"], total_kopecks=payment.refunded,
                ))
            if row["status"] == "paid":
                if payment.refunded > row["refunded_kopecks"]:
                    db.execute(orders.update().where(orders.c.id == row["id"]).values(
                        refunded_kopecks=payment.refunded,
                    ))
                    db.execute(outbox.update().where(outbox.c.order_id == row["id"]).values(
                        review_reason=None,
                        next_attempt=sa.func.now(),
                    ))
                return
            values = {"provider_id": payment.id, "provider_shop_id": self.shop_id}
            if payment.checkout_url:
                values["checkout_url"] = payment.checkout_url
            if payment.status == "succeeded":
                if not payment.paid:
                    values["status"] = "review"
                else:
                    values.update(
                        status="paid", paid_at=sa.func.now(), checkout_url=None,
                        lava_paid_seconds=payment.paid_seconds,
                        refunded_kopecks=payment.refunded,
                        next_check=datetime.now(timezone.utc) + timedelta(hours=1),
                    )
                    db.execute(insert(outbox).values(
                        order_id=row["id"],
                    ).on_conflict_do_nothing(index_elements=[outbox.c.order_id]))
            elif payment.status == "canceled":
                values.update(status="canceled", checkout_url=None)
            elif payment.status == "waiting_for_capture":
                values["status"] = "review"
            else:
                now = datetime.now(timezone.utc)
                delay = (timedelta(seconds=15) if now - row["created_at"] < timedelta(minutes=15)
                         else timedelta(minutes=5))
                # Replace the worker lease only after a verified provider response.
                values.update(status="pending", next_check=now + delay)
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

    def verify_refund_notification(self, refund_id: UUID) -> None:
        refund = self.provider.get_refund(refund_id)
        payment = self.provider.get(refund.payment_id)
        if payment.refunded < refund.amount:
            raise PaymentError("Payment refund total not yet verified")
        self.apply(payment)

    def run_due(self, limit: int = 20) -> int:
        # Lease due work briefly, then release DB locks before network I/O.
        with self.engine.begin() as db:
            ids = db.execute(sa.select(orders.c.id).where(
                self.scope(), orders.c.status.in_(("creating", "pending")),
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
        with self.engine.begin() as db:
            paid = db.execute(sa.select(orders.c.id, orders.c.provider_id).where(
                self.scope(), orders.c.status == "paid", orders.c.provider_id.is_not(None),
                orders.c.refunded_kopecks < orders.c.amount_kopecks,
                orders.c.next_check <= sa.func.now(),
            ).order_by(orders.c.next_check, orders.c.id).limit(limit)
                .with_for_update(skip_locked=True)).all()
            if paid:
                db.execute(orders.update().where(orders.c.id.in_([row.id for row in paid])).values(
                    next_check=datetime.now(timezone.utc) + timedelta(hours=1),
                ))
        for row in paid:
            try:
                payment = self.provider.get(row.provider_id)
                if payment.order_id != row.id:
                    raise OrderConflict("Provider order ID mismatch")
                self.apply(payment)
            except Exception:
                log.warning("Refund reconciliation failed for order %s", row.id)
        return len(ids) + len(paid)


def payment_test_mode() -> bool:
    mode = os.environ.get("YOOKASSA_MODE", "test")
    if mode not in {"test", "live"}:
        raise ValueError("Invalid YooKassa mode")
    return mode == "test"


def new_order_provider() -> str:
    """Select the sole provider for new sales independently of legacy polling."""
    default = "lava_top" if os.environ.get("LAVA_LIVE_ENABLED") == "1" else "yookassa"
    provider = os.environ.get("PAYMENT_NEW_PROVIDER", default)
    if provider not in {"lava_top", "yookassa"}:
        raise ValueError("Invalid new payment provider")
    return provider


def billing_from_env() -> Billing:
    test_mode = payment_test_mode()
    flag = "YOOKASSA_TEST_ENABLED" if test_mode else "YOOKASSA_LIVE_ENABLED"
    if os.environ.get(flag) != "1":
        raise RuntimeError("YooKassa integration is disabled")
    provider = YooKassa(os.environ["YOOKASSA_SHOP_ID"], os.environ["YOOKASSA_SECRET_KEY"],
                       test_mode=test_mode)
    engine = sa.create_engine(os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True)
    return Billing(engine, provider)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    from tudasudavpn.payment_registry import billing_registry_from_env

    billing = billing_registry_from_env()
    interval = int(os.environ.get("PAYMENT_POLL_SECONDS", "15"))
    if not 1 <= interval <= 3600:
        raise ValueError("Invalid payment polling interval")
    try:
        # The due timestamps, not the process tick, determine provider API cadence.
        # Keep Lava independent of potentially slow YooKassa requests.
        from concurrent.futures import ThreadPoolExecutor

        def poll(provider):
            try:
                return provider.run_due()
            except Exception:
                log.error("Payment polling failed for %s", provider.provider_name)
                return 0

        with ThreadPoolExecutor(max_workers=len(billing.providers)) as pool:
            jobs = {}
            due = {provider: 0.0 for provider in billing.providers}
            while True:
                now = time.monotonic()
                for provider in billing.providers:
                    job = jobs.get(provider)
                    if job is not None and not job.done():
                        continue
                    if now < due[provider]:
                        continue
                    jobs[provider] = pool.submit(poll, provider)
                    due[provider] = now + (1 if provider.provider_name == "lava_top" else interval)
                time.sleep(0.5)
    finally:
        billing.close()


if __name__ == "__main__":
    main()
