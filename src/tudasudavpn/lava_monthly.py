"""Durable, polling-only Lava subscriptions. Every paid invoice owns one ledger row."""

import logging
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from cryptography.fernet import InvalidToken
from sqlalchemy.dialects.postgresql import insert

from tudasudavpn.bot_store import metadata, users
from tudasudavpn.lava_diagnostics import event
from tudasudavpn.lava_recurring import (
    LavaRecurring,
    configured_monthly_offer,
    monthly_offer_binding,
)
from tudasudavpn.payments import OrderConflict, Payment, PaymentError, orders

log = logging.getLogger(__name__)
CONTRACT_POLL = timedelta(minutes=5)
CLOSED_RECONCILIATION = timedelta(days=30)

contracts = sa.Table(
    "lava_monthly_contracts", metadata,
    sa.Column("order_id", sa.ForeignKey(orders.c.id), primary_key=True),
    sa.Column("user_id", sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("encrypted_email", sa.LargeBinary(), nullable=False),
    sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("next_check", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
    sa.Column("last_status", sa.String(16), nullable=False, server_default="NEW"),
    sa.Column("provider_expires_at", sa.DateTime(timezone=True)),
    sa.Column("cancel_requested_at", sa.DateTime(timezone=True)),
    sa.Column("cancel_attempted_at", sa.DateTime(timezone=True)),
    sa.Column("closed_at", sa.DateTime(timezone=True)),
    sa.CheckConstraint(
        "last_status IN ('NEW','ACTIVE','CANCELLED','FAILED')",
        name="ck_lava_monthly_contract_status",
    ),
)
sa.Index("uq_lava_open_monthly_contract", contracts.c.user_id, unique=True,
         postgresql_where=contracts.c.closed_at.is_(None))
sa.Index("ix_lava_monthly_contract_due", contracts.c.next_check)


def recurring_payment(row, observation) -> Payment:
    status = {"NEW": "pending", "IN_PROGRESS": "pending",
              "COMPLETED": "succeeded", "FAILED": "canceled"}[observation.status]
    seconds = None
    if status == "succeeded":
        if (observation.amount_kopecks != row["amount_kopecks"]
                or observation.expires_at is None):
            raise OrderConflict("Unverified recurring receipt")
        seconds = int((observation.expires_at - observation.observed_at).total_seconds())
        # Calendar months vary. Reject an incoherent provider period instead of
        # silently granting an arbitrary duration or using a fixed 30 days.
        if not 27 * 86400 <= seconds <= 35 * 86400:
            raise OrderConflict("Unverified monthly billing period")
    return Payment(observation.id, row["id"], row["amount_kopecks"], status,
                   status == "succeeded", False, row["refunded_kopecks"], None, seconds)


class MonthlyBillingMixin:
    """Used only by LavaBilling; existing subscriptions are reconciled even if sales close."""

    def _init_monthly(self, *, enabled: bool, admin_only: bool) -> None:
        self.monthly_enabled = enabled and self.email_cipher is not None
        self.monthly_admin_only = admin_only
        self.recurring = LavaRecurring(self.client)

    def monthly_option(self, plan_id: int, revision: int, *, admin_access: bool):
        if not self.monthly_enabled or (self.monthly_admin_only and not admin_access):
            return None
        try:
            return monthly_offer_binding(self.engine, plan_id, revision)
        except PaymentError:
            return None

    def create_monthly_order(self, order_id: UUID, user_id: int, plan_id: int, revision: int,
                             return_url: str, *, admin_access: bool, admin_only_required: bool):
        if not self.monthly_enabled or (self.monthly_admin_only and not admin_access):
            raise OrderConflict("Monthly checkout unavailable")
        offer = configured_monthly_offer(
            self.engine, self.recurring, plan_id, revision, order_id=order_id,
        )
        row = self.create_order(
            order_id, user_id, plan_id, revision, return_url, admin_access=admin_access,
            admin_only_required=admin_only_required, lava_payment_method="CARD",
            lava_monthly_offer_id=offer.id,
        )
        if row["amount_kopecks"] != offer.amount_kopecks:
            raise OrderConflict("Monthly tariff changed")
        return row

    def claim_monthly(self, db, row, email: str, *, admin_access: bool) -> None:
        if not self.monthly_enabled or (self.monthly_admin_only and not admin_access):
            event(row["id"], "monthly_claim", "checkout_unavailable", warning=True)
            raise OrderConflict("Monthly checkout unavailable")
        if row["lava_parent_order_id"] is not None or not self.email_cipher:
            event(row["id"], "monthly_claim", "invalid_checkout", warning=True)
            raise OrderConflict("Invalid monthly checkout")
        # A partial unique index reserves one open contract for a customer,
        # regardless of repeated catalog messages, devices or selected tariff.
        encrypted = self.email_cipher.encrypt(f'{row["id"]}:{row["user_id"]}:{email}'.encode())
        claimed = db.scalar(insert(contracts).values(
            order_id=row["id"], user_id=row["user_id"], encrypted_email=encrypted,
            next_check=datetime.now(timezone.utc) + CONTRACT_POLL,
        ).on_conflict_do_nothing().returning(contracts.c.order_id))
        if claimed is None:
            event(row["id"], "monthly_claim", "another_contract_open", warning=True)
            raise OrderConflict("Another monthly contract is open; manage it first")

    def get_monthly_payment(self, row) -> Payment:
        parent_order_id = row["lava_parent_order_id"]
        if parent_order_id is None:
            observation = self.recurring.get_initial_invoice(
                row["provider_id"], order_id=row["id"], amount_kopecks=row["amount_kopecks"],
            )
        else:
            parent = self.order(parent_order_id)
            if (parent is None or parent["user_id"] != row["user_id"]
                    or parent["lava_monthly_offer_id"] != row["lava_monthly_offer_id"]
                    or parent["lava_parent_order_id"] is not None or not parent["provider_id"]
                    or parent["amount_kopecks"] != row["amount_kopecks"]):
                raise OrderConflict("Monthly parent order mismatch")
            observation = self.recurring.get_renewal_invoice(
                row["provider_id"], parent_id=parent["provider_id"],
                amount_kopecks=row["amount_kopecks"],
            )
        return recurring_payment(row, observation)

    def monthly_status(self, user_id: int, order_id: UUID | None = None):
        """Return ownership-scoped display fields only; original email is never exposed."""
        with self.engine.connect() as db:
            return db.execute(sa.select(
                contracts.c.order_id, contracts.c.last_status, contracts.c.closed_at,
                contracts.c.cancel_requested_at, contracts.c.cancel_attempted_at,
                contracts.c.provider_expires_at, orders.c.plan_name, orders.c.amount_kopecks,
                orders.c.status.label("order_status"),
            ).join(orders, contracts.c.order_id == orders.c.id).where(
                contracts.c.user_id == user_id, self.scope(),
                sa.true() if order_id is None else contracts.c.order_id == order_id,
            ).order_by(contracts.c.closed_at.is_not(None), contracts.c.consented_at.desc())
                .limit(1)).mappings().one_or_none()

    def _monthly_record(self, order_id: UUID):
        with self.engine.connect() as db:
            return db.execute(sa.select(contracts).join(
                orders, contracts.c.order_id == orders.c.id,
            ).where(contracts.c.order_id == order_id, self.scope())).mappings().one_or_none()

    def _record_renewal(self, parent, invoice) -> None:
        # The provider renewal invoice ID is globally unique; deterministic UUID
        # plus provider_id unique prevents duplicate ledger even after a crash.
        order_id = uuid5(NAMESPACE_URL, f"tudasudavpn:lava:renewal:{invoice.id}")
        with self.engine.begin() as db:
            root = db.execute(sa.select(orders).where(
                orders.c.id == parent["id"], self.scope(),
            ).with_for_update()).mappings().one()
            if root["status"] != "paid" or root["provider_id"] != parent["provider_id"]:
                raise OrderConflict("Monthly parent not paid")
            values = {key: root[key] for key in (
                "user_id", "access_epoch", "plan_id", "plan_revision", "plan_name",
                "duration_days", "amount_kopecks", "provider_name", "provider_test",
                "provider_shop_id", "return_url", "lava_payment_method", "lava_monthly_offer_id",
            )}
            db.execute(insert(orders).values(
                id=order_id, provider_id=invoice.id, lava_parent_order_id=root["id"],
                **values,
            ).on_conflict_do_nothing())
            row = db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(),
            )).mappings().one_or_none()
            if (row is None or row["provider_id"] != invoice.id
                    or row["lava_parent_order_id"] != root["id"]
                    or any(row[key] != value for key, value in values.items())):
                raise OrderConflict("Renewal ledger identity conflict")
        # The ledger row can survive a process crash before apply(); polling
        # discovers it again and applies the same independently verified invoice.
        self.apply(recurring_payment(row, invoice))

    def _cancel_claim(self, order_id: UUID) -> str | None:
        now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            row = db.execute(sa.select(contracts).where(
                contracts.c.order_id == order_id,
            ).with_for_update()).mappings().one_or_none()
            if (row is None or row["closed_at"] is not None
                    or row["cancel_requested_at"] is None
                    or (row["cancel_attempted_at"] is not None
                        and row["cancel_attempted_at"] > now - CONTRACT_POLL)):
                return None
            try:
                owner_order, owner_user, email = self.email_cipher.decrypt(
                    bytes(row["encrypted_email"]),
                ).decode().split(":", 2)
                if owner_order != str(order_id) or owner_user != str(row["user_id"]):
                    raise ValueError
                self.client.validate_email(email)
            except (InvalidToken, ValueError, UnicodeError, AttributeError):
                raise PaymentError("Original subscription email unavailable") from None
            db.execute(contracts.update().where(contracts.c.order_id == order_id).values(
                cancel_attempted_at=now,
            ))
        return email

    def _observe_contract(self, order_id, snapshot) -> None:
        values = {}
        if snapshot.subscription_status is not None:
            values["last_status"] = snapshot.subscription_status
        if snapshot.expires_at is not None:
            values["provider_expires_at"] = snapshot.expires_at
        if (snapshot.subscription_status in ("CANCELLED", "FAILED")
                or snapshot.subscription_status is None and snapshot.status == "FAILED"):
            values["closed_at"] = sa.func.coalesce(contracts.c.closed_at, sa.func.now())
            values["last_status"] = snapshot.subscription_status or "FAILED"
        if values:
            with self.engine.begin() as db:
                # A stale ACTIVE response must never reopen a verified closed contract.
                db.execute(contracts.update().where(
                    contracts.c.order_id == order_id, contracts.c.closed_at.is_(None),
                ).values(**values))

    def sync_monthly(self, order_id: UUID) -> None:
        parent = self.order(order_id)
        contract = self._monthly_record(order_id)
        if (parent is None or contract is None or not parent["provider_id"]
                or parent["lava_parent_order_id"] is not None
                or parent["user_id"] != contract["user_id"]):
            return
        snapshot = self.recurring.get_subscription(
            parent["provider_id"], order_id=order_id, amount_kopecks=parent["amount_kopecks"],
        )
        # Subscription discovery has its own cadence. A late completed first
        # invoice is verified once on discovery, never treated as a paid redirect.
        if (parent["status"] not in ("paid", "canceled")
                and snapshot.status in ("COMPLETED", "FAILED")):
            self.apply(self.get_monthly_payment(parent))
            parent = self.order(order_id)
        inconsistent = parent["status"] == "canceled" and (
            snapshot.status == "COMPLETED" or snapshot.subscription_status == "ACTIVE"
        )
        if inconsistent:
            # Never silently reopen a terminal ledger order. Stop future
            # charges and surface the contradictory provider state for review.
            log.error("Canceled monthly order reported as active/paid: %s", order_id)
        with self.engine.begin() as db:
            customer = db.execute(sa.select(users.c.blocked, users.c.access_epoch).where(
                users.c.id == parent["user_id"],
            )).one()
            if (inconsistent or customer.blocked
                    or customer.access_epoch != parent["access_epoch"]):
                db.execute(contracts.update().where(
                    contracts.c.order_id == order_id, contracts.c.closed_at.is_(None),
                ).values(cancel_requested_at=sa.func.coalesce(
                    contracts.c.cancel_requested_at, sa.func.now(),
                )))
        # Retry an ambiguous cancellation only after a fresh non-terminal
        # observation, never based on a timeout alone. Preserve paid access.
        if (snapshot.subscription_status == "ACTIVE"
                or snapshot.subscription_status is None
                and snapshot.status in ("NEW", "IN_PROGRESS")):
            email = self._cancel_claim(order_id)
            if email is not None:
                self.recurring.request_cancellation(parent["provider_id"], buyer_email=email)
                snapshot = self.recurring.get_subscription(
                    parent["provider_id"], order_id=order_id,
                    amount_kopecks=parent["amount_kopecks"],
                )
        if parent["status"] == "paid":
            for ref in sorted(snapshot.renewals, key=lambda ref: (ref.observed_at, ref.id)):
                if ref.status != "COMPLETED":
                    continue
                with self.engine.connect() as db:
                    existing = db.execute(sa.select(orders.c.status, orders.c.lava_parent_order_id)
                                          .where(orders.c.provider_id == ref.id)).one_or_none()
                if existing is not None and existing.lava_parent_order_id != order_id:
                    raise OrderConflict("Renewal belongs to another subscription")
                if existing is not None and existing.status == "paid":
                    continue
                observation = self.recurring.get_renewal_invoice(
                    ref.id, parent_id=parent["provider_id"],
                    amount_kopecks=parent["amount_kopecks"],
                )
                if observation.status == "COMPLETED":
                    self._record_renewal(parent, observation)
        self._observe_contract(order_id, snapshot)

    def cancel_monthly(self, order_id: UUID, user_id: int):
        with self.engine.begin() as db:
            row = db.execute(sa.select(contracts).join(
                orders, contracts.c.order_id == orders.c.id,
            ).where(contracts.c.order_id == order_id, contracts.c.user_id == user_id,
                    self.scope()).with_for_update(of=contracts)).mappings().one_or_none()
            if row is None:
                raise OrderConflict("Unknown monthly subscription")
            if row["closed_at"] is None:
                db.execute(contracts.update().where(contracts.c.order_id == order_id).values(
                    cancel_requested_at=sa.func.coalesce(
                        contracts.c.cancel_requested_at, sa.func.now(),
                    ),
                    next_check=sa.func.now(),
                ))
        try:
            self.sync_monthly(order_id)
        except PaymentError:
            # Intent persists; the worker reads the provider after ambiguous DELETE.
            log.warning("Monthly cancellation requires reconciliation for order %s", order_id)
        return self.monthly_status(user_id, order_id)

    def run_monthly_due(self, limit: int) -> int:
        now = datetime.now(timezone.utc)
        with self.engine.begin() as db:
            ids = db.execute(sa.select(contracts.c.order_id).join(
                orders, contracts.c.order_id == orders.c.id,
            ).where(
                self.scope(), orders.c.provider_id.is_not(None),
                contracts.c.next_check <= now,
                sa.or_(contracts.c.closed_at.is_(None),
                       contracts.c.closed_at >= now - CLOSED_RECONCILIATION),
            ).order_by(contracts.c.next_check, contracts.c.order_id).limit(limit)
                .with_for_update(of=contracts, skip_locked=True)).scalars().all()
            if ids:
                db.execute(contracts.update().where(contracts.c.order_id.in_(ids)).values(
                    next_check=sa.case(
                        (contracts.c.closed_at.is_not(None), now + timedelta(hours=1)),
                        else_=now + CONTRACT_POLL,
                    ),
                ))
        for order_id in ids:
            try:
                self.sync_monthly(order_id)
            except Exception:
                log.warning("Monthly reconciliation failed for order %s", order_id)
        return len(ids)
