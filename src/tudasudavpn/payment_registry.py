"""Registry that dispatches every payment operation to its owning provider."""

import logging
import os
from uuid import UUID

import sqlalchemy as sa
from cryptography.fernet import Fernet

from tudasudavpn.lava_billing import LavaBilling
from tudasudavpn.lava_top import LavaTop
from tudasudavpn.payments import Billing, OrderConflict, YooKassa, orders, payment_test_mode

log = logging.getLogger(__name__)


class BillingRegistry:
    def __init__(self, providers):
        self.providers = tuple(providers)
        if not self.providers:
            raise ValueError("No payment providers enabled")
        self.engine = self.providers[0].engine
        self.test_mode = self.providers[0].test_mode
        if any(p.engine is not self.engine or p.test_mode is not self.test_mode
               for p in self.providers):
            raise ValueError("Payment providers must share database and mode")
        if len({p.provider_name for p in self.providers}) != len(self.providers):
            raise ValueError("Duplicate payment provider")
        self.provider = self

    def scope(self):
        return sa.or_(*(p.scope() for p in self.providers))

    def matches(self, row):
        return any(p.matches(row) for p in self.providers)

    def order(self, order_id):
        with self.engine.connect() as db:
            return db.execute(sa.select(orders).where(
                orders.c.id == order_id, self.scope(),
            )).mappings().one_or_none()

    def for_row(self, row):
        for provider in self.providers:
            if provider.matches(row):
                return provider
        raise OrderConflict("Payment provider unavailable")

    def get(self, payment_id):
        with self.engine.connect() as db:
            row = db.execute(sa.select(orders).where(
                orders.c.provider_id == payment_id, self.scope(),
            )).mappings().one_or_none()
        if row is None:
            raise OrderConflict("Unknown payment")
        payment = self.for_row(row).provider.get(payment_id)
        if payment.order_id != row["id"] or payment.id != payment_id:
            raise OrderConflict("Payment identity conflict")
        return payment

    def apply(self, payment):
        row = self.order(payment.order_id)
        if row is None:
            raise OrderConflict("Unknown payment order")
        self.for_row(row).apply(payment)

    def run_due(self):
        count = 0
        for provider in self.providers:
            try:
                count += provider.run_due()
            except Exception:
                log.error("Payment polling failed for %s", provider.provider_name)
        return count

    def close(self):
        for provider in self.providers:
            provider.provider.http.close()
        self.engine.dispose()


def lava_from_env(engine=None):
    if payment_test_mode() or os.environ.get("LAVA_LIVE_ENABLED") != "1":
        return None
    own_engine = engine is None
    if own_engine:
        engine = sa.create_engine(
            os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True,
        )
    try:
        merchant = os.environ["LAVA_MERCHANT_ID"]
        offer = UUID(os.environ["LAVA_OFFER_ID"])
        email_key = os.environ.get("LAVA_EMAIL_ENCRYPTION_KEY", "").strip()
        email_cipher = Fernet(email_key) if email_key else None
        if email_cipher is None:
            log.warning("Lava buyer email storage is disabled")
        return LavaBilling(
            engine, LavaTop(os.environ["LAVA_API_KEY"]), merchant, offer,
            email_cipher=email_cipher,
            monthly_enabled=os.environ.get("LAVA_RECURRING_ENABLED") == "1",
            monthly_admin_only=os.environ.get("LAVA_RECURRING_ADMIN_ONLY", "1") != "0",
        )
    except Exception:
        if own_engine:
            engine.dispose()
        raise


def billing_registry_from_env():
    test_mode = payment_test_mode()
    engine = sa.create_engine(os.environ["DATABASE_URL"], hide_parameters=True,
                              pool_pre_ping=True)
    providers = []
    try:
        mode = "TEST" if test_mode else "LIVE"
        if os.environ.get(f"YOOKASSA_{mode}_ENABLED") == "1":
            client = YooKassa(os.environ["YOOKASSA_SHOP_ID"],
                              os.environ["YOOKASSA_SECRET_KEY"], test_mode=test_mode)
            providers.append(Billing(engine, client))
        lava = lava_from_env(engine)
        if lava is not None:
            providers.append(lava)
        return BillingRegistry(providers)
    except Exception:
        for provider in providers:
            provider.provider.http.close()
        engine.dispose()
        raise
