"""Lava.top: durable, polling-only integration with the shared payment outbox."""

import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.dialects.postgresql import insert

from tudasudavpn.bot_store import metadata, plans, users
from tudasudavpn.lava_diagnostics import event
from tudasudavpn.lava_monthly import MonthlyBillingMixin, contracts
from tudasudavpn.lava_recurring import MonthlyOffer, configured_monthly_offer
from tudasudavpn.lava_top import LavaTop
from tudasudavpn.payments import Billing, OrderConflict, Payment, PaymentError, orders

log = logging.getLogger(__name__)
POLL_INTERVAL = timedelta(seconds=15)
POLL_WINDOW = timedelta(minutes=5)
EMAIL_DRAFT_WINDOW = timedelta(minutes=30)
attempts = sa.Table(
    "lava_invoice_attempts", metadata,
    sa.Column("order_id", sa.ForeignKey(orders.c.id), primary_key=True),
    sa.Column("offer_id", sa.Uuid(), nullable=False),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("invoice_created_at", sa.DateTime(timezone=True)),
)


buyer_emails = sa.Table(
    "lava_buyer_emails", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True),
    sa.Column("encrypted_email", sa.LargeBinary(), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
)


class LavaBilling(MonthlyBillingMixin, Billing):
    provider_name = "lava_top"
    test_mode = False

    def __init__(
        self, engine, client: LavaTop, merchant: str, offer: UUID,
        *, email_cipher: Fernet | None = None, monthly_enabled: bool = False,
        monthly_admin_only: bool = True,
    ):
        if not 1 <= len(merchant) <= 64 or not merchant.isascii():
            raise ValueError("Lava merchant scope required")
        self.engine = engine
        self.client = client
        self.provider = self
        self.http = client.http
        self.shop_id = merchant
        self.offer = offer
        self.email_cipher = email_cipher
        self._init_monthly(enabled=monthly_enabled, admin_only=monthly_admin_only)

    def saved_email(self, user_id: int) -> str | None:
        if self.email_cipher is None:
            return None
        with self.engine.connect() as db:
            value = db.scalar(sa.select(buyer_emails.c.encrypted_email).where(
                buyer_emails.c.user_id == user_id,
            ))
        if value is None:
            return None
        try:
            owner, email = self.email_cipher.decrypt(value).decode("utf-8").split(":", 1)
            if owner != str(user_id):
                raise ValueError("Email owner mismatch")
            self.client.validate_email(email)
            return email
        except (InvalidToken, ValueError, UnicodeError):
            raise PaymentError("Saved payment email unavailable") from None

    def _save_email(self, db, user_id: int, email: str) -> None:
        if self.email_cipher is None:
            return
        encrypted = self.email_cipher.encrypt(f"{user_id}:{email}".encode("utf-8"))
        db.execute(insert(buyer_emails).values(
            user_id=user_id, encrypted_email=encrypted,
        ).on_conflict_do_update(
            index_elements=[buyer_emails.c.user_id],
            set_={"encrypted_email": encrypted, "updated_at": sa.func.now()},
        ))

    def recent_bot_email_orders(
        self, user_id: int, return_url: str, *, admin_access: bool,
        admin_only_required: bool,
    ):
        """At most two recent owned bot orders; no guessing among checkout intents."""
        query = sa.select(
            orders.c.id, orders.c.status,
            sa.exists(sa.select(1).where(attempts.c.order_id == orders.c.id)).label("attempted"),
        ).join(plans, plans.c.id == orders.c.plan_id).where(
            self.scope(), orders.c.user_id == user_id, orders.c.return_url == return_url,
            orders.c.lava_parent_order_id.is_(None),
            orders.c.created_at >= datetime.now(timezone.utc) - EMAIL_DRAFT_WINDOW,
        )
        if not admin_access:
            query = query.where(~plans.c.admin_only)
        if admin_only_required:
            query = query.where(plans.c.admin_only)
        with self.engine.connect() as db:
            return db.execute(
                query.order_by(orders.c.created_at.desc(), orders.c.id).limit(2),
            ).mappings().all()

    def start_invoice(
        self, order_id: UUID, email: str, *, admin_access: bool = False,
        admin_only_required: bool = False,
    ):
        """One irreversible POST claim per order; never replay a lost response."""
        try:
            self.client.validate_email(email)
        except ValueError:
            event(order_id, "invoice_preflight", "invalid_email", warning=True)
            raise
        event(order_id, "invoice_preflight", "started")
        initial = self.order(order_id)
        if initial is None:
            event(order_id, "invoice_preflight", "order_not_found", warning=True)
            raise OrderConflict("Unknown Lava order")
        if initial["lava_monthly_offer_id"] is not None and initial["status"] == "creating":
            if initial["lava_parent_order_id"] is not None:
                raise OrderConflict("Renewals are provider-created only")
            offer = configured_monthly_offer(
                self.engine, self.recurring, initial["plan_id"], initial["plan_revision"],
                order_id=order_id,
            )
            if (offer.id != initial["lava_monthly_offer_id"]
                    or offer.amount_kopecks != initial["amount_kopecks"]):
                event(order_id, "invoice_preflight", "monthly_offer_changed", warning=True)
                raise OrderConflict("Monthly offer changed")
        with self.engine.begin() as db:
            row = db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(),
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                raise OrderConflict("Unknown Lava order")
            restricted = db.scalar(sa.select(plans.c.admin_only).where(
                plans.c.id == row["plan_id"],
            ))
            if (restricted and not admin_access) or (admin_only_required and not restricted):
                event(order_id, "invoice_claim", "tariff_unavailable", warning=True)
                raise OrderConflict("Tariff unavailable")
            if row["provider_id"] or row["status"] in {"paid", "canceled"}:
                return row
            customer = db.execute(sa.select(users.c.blocked, users.c.access_epoch).where(
                users.c.id == row["user_id"],
            ).with_for_update()).one()
            if customer.blocked or customer.access_epoch != row["access_epoch"]:
                event(order_id, "invoice_claim", "customer_unavailable", warning=True)
                raise OrderConflict("Customer unavailable")
            monthly = row["lava_monthly_offer_id"] is not None
            if row["lava_parent_order_id"] is not None:
                raise OrderConflict("Renewals are provider-created only")
            claimed = db.scalar(insert(attempts).values(
                order_id=order_id, offer_id=row["lava_monthly_offer_id"] or self.offer,
            ).on_conflict_do_nothing().returning(attempts.c.order_id))
            if claimed is None:
                event(order_id, "invoice_claim", "already_claimed")
                return row
            if monthly:
                self.claim_monthly(db, row, email, admin_access=admin_access)
            self._save_email(db, row["user_id"], email)
            # Suppress recovery while the original HTTP request may still be in flight.
            db.execute(orders.update().where(orders.c.id == order_id).values(
                status="review", next_check=sa.func.now() + timedelta(seconds=45),
            ))
        event(order_id, "invoice_claim", "committed")
        try:
            if monthly:
                invoice = self.recurring.create_initial_checkout(
                    order_id=order_id, email=email, return_url=row["return_url"],
                    offer=MonthlyOffer(row["lava_monthly_offer_id"], row["amount_kopecks"]),
                )
            else:
                invoice = self.client.create_invoice(
                    order_id=order_id, offer_id=self.offer, email=email,
                    amount_kopecks=row["amount_kopecks"], return_url=row["return_url"],
                    payment_method=row["lava_payment_method"] or "CARD",
                )
        except (PaymentError, ValueError):
            event(order_id, "invoice_create", "reconciliation_required", warning=True)
            return self.order(order_id)
        now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            # No paid transition here, even if POST claims it was completed.
            current = db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(),
            ).with_for_update()).mappings().one()
            if current["provider_id"] not in (None, invoice.id):
                raise OrderConflict("Lava invoice identity conflict")
            db.execute(attempts.update().where(attempts.c.order_id == order_id).values(
                invoice_created_at=now,
            ))
            if current["status"] not in ("paid", "canceled"):
                db.execute(orders.update().where(orders.c.id == order_id).values(
                    provider_id=invoice.id, checkout_url=invoice.checkout_url,
                    status="pending", next_check=now + POLL_INTERVAL,
                ))
        event(order_id, "invoice_create", "recorded")
        return self.order(order_id)

    def get(self, payment_id: UUID) -> Payment:
        """Authenticated provider lookup for the shared ACK-gated worker."""
        with self.engine.connect() as db:
            row = db.execute(sa.select(orders).where(
                self.scope(), orders.c.provider_id == payment_id,
            )).mappings().one_or_none()
        if row is None:
            raise OrderConflict("Lava invoice does not belong to this merchant")
        if row["lava_monthly_offer_id"] is not None:
            return self.get_monthly_payment(row)
        observed = self.client.get_invoice(payment_id, order_id=row["id"])
        status = {"NEW": "pending", "IN_PROGRESS": "pending",
                  "COMPLETED": "succeeded", "FAILED": "canceled"}[observed.status]
        amount = observed.amount_kopecks
        if status == "succeeded" and amount != row["amount_kopecks"]:
            raise OrderConflict("Lava receipt amount mismatch")
        # No documented refund total in GET /invoices. Zero is only the known
        # refund amount; refund/dispute review remains an operator responsibility.
        return Payment(payment_id, row["id"], row["amount_kopecks"], status,
                       status == "succeeded", False, row["refunded_kopecks"], None)

    def reconcile(self, order_id: UUID, *, manual: bool = False):
        """Manual checks may recover late payments; automatic checks expire."""
        row = self.order(order_id)
        if row is None or row["status"] in {"paid", "canceled"}:
            return row
        now = datetime.now(timezone.utc)
        with self.engine.connect() as db:
            attempt = db.execute(sa.select(attempts).where(
                attempts.c.order_id == order_id,
            )).mappings().one_or_none()
        if attempt is None:
            return row
        deadline = (attempt["invoice_created_at"] or attempt["started_at"]) + POLL_WINDOW
        if not manual and now >= deadline:
            return self._finish_window(order_id)
        if row["provider_id"] is None:
            # A bounded history scan can recover a lost POST result, never create anew.
            finder = (self.recurring.find_initial_invoice if row["lava_monthly_offer_id"]
                      else self.client.find_invoice)
            found = finder(
                order_id, since=attempt["started_at"] - timedelta(minutes=1), until=now,
                deadline=None if manual else deadline,
            )
            if found is None:
                return row
            with self.engine.begin() as db:
                current = db.execute(sa.select(orders).where(
                    orders.c.id == order_id, self.scope(),
                ).with_for_update()).mappings().one()
                if current["provider_id"] not in (None, found):
                    raise OrderConflict("Lava invoice identity conflict")
                if current["status"] in {"paid", "canceled"}:
                    return current
                db.execute(orders.update().where(orders.c.id == order_id).values(
                    provider_id=found,
                ))
            event(order_id, "reconciliation", "invoice_recovered")
            row = self.order(order_id)
        if not manual and datetime.now(timezone.utc) >= deadline:
            return self._finish_window(order_id)
        payment = self.get(row["provider_id"])
        self.apply(payment)
        if payment.status in ("succeeded", "canceled"):
            event(order_id, "reconciliation", payment.status)
        if row["lava_monthly_offer_id"] and payment.status in ("succeeded", "canceled"):
            with self.engine.begin() as db:
                db.execute(contracts.update().where(
                    contracts.c.order_id == order_id,
                ).values(next_check=sa.func.now()))
        # Shared Billing.apply has YooKassa-specific backoff. Override it for Lava.
        with self.engine.begin() as db:
            db.execute(orders.update().where(
                orders.c.id == order_id, self.scope(), orders.c.status == "pending",
            ).values(next_check=now + POLL_INTERVAL))
        if datetime.now(timezone.utc) >= deadline:
            return self._finish_window(order_id)
        return self.order(order_id)

    def _finish_window(self, order_id: UUID):
        with self.engine.begin() as db:
            db.execute(orders.update().where(
                orders.c.id == order_id, self.scope(),
                orders.c.status.in_(("creating", "pending")),
            ).values(status="review"))
        return self.order(order_id)

    def manual_check(self, order_id: UUID, user_id: int):
        """Private customer-triggered API check, including after the five-minute window."""
        now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            row = db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(), orders.c.user_id == user_id,
            ).with_for_update()).mappings().one_or_none()
            if row is None:
                raise OrderConflict("Unknown Lava order")
            if row["status"] in ("paid", "canceled"):
                return row
            attempt = db.execute(sa.select(attempts).where(
                attempts.c.order_id == order_id,
            )).mappings().one_or_none()
            if attempt is None or row["next_check"] > now:
                return row
            db.execute(orders.update().where(orders.c.id == order_id).values(
                next_check=now + POLL_INTERVAL,
            ))
        return self.reconcile(order_id, manual=True)

    def run_due(self, limit: int = 20) -> int:
        now = datetime.now(timezone.utc)
        deadline = sa.func.coalesce(attempts.c.invoice_created_at, attempts.c.started_at)
        with self.engine.begin() as db:
            expired = sa.select(attempts.c.order_id).where(deadline < now - POLL_WINDOW)
            db.execute(orders.update().where(
                self.scope(), orders.c.status.in_(("creating", "pending")),
                orders.c.id.in_(expired),
            ).values(status="review"))
            ids = db.execute(sa.select(orders.c.id).join(attempts).where(
                self.scope(), orders.c.status.in_(("pending", "review")),
                deadline >= now - POLL_WINDOW, orders.c.next_check <= now,
            ).order_by(orders.c.next_check, orders.c.id).limit(limit)
                .with_for_update(of=orders, skip_locked=True)).scalars().all()
            if ids:
                db.execute(orders.update().where(orders.c.id.in_(ids)).values(
                    next_check=now + POLL_INTERVAL,
                ))
        for order_id in ids:
            try:
                self.reconcile(order_id)
            except Exception:
                log.warning("Lava API reconciliation failed for order %s", order_id)
        return len(ids) + self.run_monthly_due(limit)
