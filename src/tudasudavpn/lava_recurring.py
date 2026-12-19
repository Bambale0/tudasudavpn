"""Verified Lava subscription API contract. No automatic charge or VPN grant here."""

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import httpx
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from tudasudavpn.bot_store import plans, settings
from tudasudavpn.lava_diagnostics import event, upstream_failure
from tudasudavpn.lava_top import AmbiguousInvoice, CreatedInvoice, LavaTop, receipt_amount
from tudasudavpn.payments import PaymentError, https_url

log = logging.getLogger(__name__)
MONTHLY_OFFERS_SETTING = "lava_monthly_offers"

STATES = {"NEW", "IN_PROGRESS", "COMPLETED", "FAILED"}
SUBSCRIPTION_STATES = {"ACTIVE", "CANCELLED", "FAILED"}


@dataclass(frozen=True)
class MonthlyOffer:
    id: UUID
    amount_kopecks: int


@dataclass(frozen=True)
class RecurringInvoice:
    id: UUID
    status: str
    observed_at: datetime
    amount_kopecks: int | None
    expires_at: datetime | None


@dataclass(frozen=True)
class RenewalReference:
    id: UUID
    status: str
    observed_at: datetime


@dataclass(frozen=True)
class SubscriptionSnapshot:
    parent_id: UUID
    status: str
    subscription_status: str | None
    expires_at: datetime | None
    renewals: tuple[RenewalReference, ...]


def utc_timestamp(value) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Invalid date")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Date must include timezone")
    return result.astimezone(timezone.utc)


def optional_timestamp(value) -> datetime | None:
    return None if value is None else utc_timestamp(value)


def exact_amount(value, expected: int) -> int:
    amount = receipt_amount(value)
    if type(expected) is not int or expected <= 0 or amount != expected:
        raise ValueError("Subscription amount mismatch")
    return amount


class LavaRecurring:
    """Transport only: a durable, consent-gated orchestrator must own every POST."""

    def __init__(self, client: LavaTop):
        self.client = client

    def _read_json(self, path: str, *, params=None):
        response = self.client.http.get(path, params=params)
        response.raise_for_status()
        return json.loads(response.content, parse_float=Decimal, parse_int=Decimal)

    def verify_monthly_offer(self, offer_id: UUID, amount_kopecks: int, *,
                             order_id: UUID | None = None) -> MonthlyOffer:
        """Reject a one-time product, missing offer or any fixed-price mismatch."""
        validation_reason = "invalid_catalog_response"
        try:
            raw = self._read_json("/api/v2/products", params={"feedVisibility": "ALL"})
            matches = []
            for product in raw["items"]:
                for offer in product.get("offers", []):
                    if UUID(offer["id"]) == offer_id:
                        matches.append((product, offer))
            if len(matches) != 1 or matches[0][0]["type"] != "SUBSCRIPTION":
                validation_reason = "subscription_offer_missing_or_ambiguous"
                raise ValueError("Not a subscription offer")
            prices = [
                p for p in matches[0][1]["prices"]
                if p.get("currency") == "RUB" and p.get("periodicity") == "MONTHLY"
            ]
            if len(prices) != 1:
                validation_reason = "monthly_rub_price_missing_or_ambiguous"
                raise ValueError("Missing or ambiguous monthly RUB price")
            validation_reason = "monthly_rub_amount_invalid_or_mismatched"
            result = MonthlyOffer(offer_id, exact_amount(prices[0], amount_kopecks))
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            upstream_failure(order_id, "monthly_offer_verify", exc,
                             validation_reason=validation_reason)
            raise PaymentError("Lava monthly offer not verified") from None
        event(order_id, "monthly_offer_verify", "verified")
        return result

    def create_initial_checkout(
        self, *, order_id: UUID, offer: MonthlyOffer, email: str, return_url: str,
    ) -> CreatedInvoice:
        """Fixed-price subscription invoice; call once only after the durable claim."""
        self.client.validate_email(email)
        checked = self.verify_monthly_offer(offer.id, offer.amount_kopecks, order_id=order_id)
        if len(return_url) > 512:
            raise ValueError("Invalid return URL")
        return_url = https_url(return_url)
        # Dynamic amount is not supported for subscription products.
        body = {
            "email": email, "offerId": str(checked.id), "currency": "RUB",
            "periodicity": "MONTHLY", "buyerLanguage": "RU",
            "paymentProvider": "SMART_GLOCAL", "paymentMethod": "CARD",
            "clientUtm": {"utm_content": str(order_id)},
            "successful_return_url": return_url,
            "failure_return_url": return_url,
            "cancel_return_url": return_url,
        }
        event(order_id, "monthly_invoice_post", "started")
        try:
            response = self.client.http.post("/api/v3/invoice", json=body)
            response.raise_for_status()
            raw = response.json()
            status = raw["status"]
            if status not in {"new", "in-progress", "completed", "failed", "cancelled"}:
                raise ValueError("Unexpected checkout status")
            url = raw.get("paymentUrl")
            if status in {"new", "in-progress"} and not url:
                raise ValueError("Missing checkout URL")
            invoice = CreatedInvoice(UUID(raw["id"]), status, https_url(url) if url else None)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            upstream_failure(order_id, "monthly_invoice_post", exc)
            raise AmbiguousInvoice("Lava subscription creation requires reconciliation") from None
        event(order_id, "monthly_invoice_post", status)
        return invoice

    def find_initial_invoice(
        self, order_id: UUID, *, since: datetime, until: datetime,
        deadline: datetime | None = None,
    ) -> UUID | None:
        return self.client.find_invoice(
            order_id, since=since, until=until, deadline=deadline,
            invoice_type="SUBSCRIPTION_FIRST_INVOICE",
        )

    def _invoice(
        self, invoice_id: UUID, *, invoice_type: str, amount_kopecks: int,
        order_id: UUID | None = None, parent_id: UUID | None = None,
    ) -> RecurringInvoice:
        try:
            raw = self._read_json(f"/api/v2/invoices/{invoice_id}")
            if UUID(raw["id"]) != invoice_id or raw["type"] != invoice_type:
                raise ValueError("Subscription invoice identity mismatch")
            if order_id is not None and raw["clientUtm"]["utm_content"] != str(order_id):
                raise ValueError("Subscription correlation mismatch")
            if parent_id is not None and UUID(raw["parentInvoice"]["id"]) != parent_id:
                raise ValueError("Subscription parent mismatch")
            status = raw["status"]
            if status not in STATES:
                raise ValueError("Unexpected invoice status")
            observed_at = utc_timestamp(raw["datetime"])
            expiry = optional_timestamp((raw.get("subscriptionDetails") or {}).get("expiredAt"))
            amount = None
            if status == "COMPLETED":
                amount = exact_amount(raw["receipt"], amount_kopecks)
                if expiry is None or expiry <= observed_at:
                    raise ValueError("Paid subscription without verified period")
            return RecurringInvoice(invoice_id, status, observed_at, amount, expiry)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise PaymentError("Lava subscription invoice verification unavailable") from None

    def get_initial_invoice(
        self, invoice_id: UUID, *, order_id: UUID, amount_kopecks: int,
    ) -> RecurringInvoice:
        return self._invoice(
            invoice_id, invoice_type="SUBSCRIPTION_FIRST_INVOICE",
            order_id=order_id, amount_kopecks=amount_kopecks,
        )

    def get_renewal_invoice(
        self, invoice_id: UUID, *, parent_id: UUID, amount_kopecks: int,
    ) -> RecurringInvoice:
        if invoice_id == parent_id:
            raise PaymentError("Renewal must not be the parent invoice")
        return self._invoice(
            invoice_id, invoice_type="SUBSCRIPTION_RENEWAL",
            parent_id=parent_id, amount_kopecks=amount_kopecks,
        )

    def get_subscription(
        self, parent_id: UUID, *, order_id: UUID, amount_kopecks: int,
    ) -> SubscriptionSnapshot:
        """Read discovery data only; individual renewal invoices still require verification."""
        try:
            raw = self._read_json(f"/api/v1/subscriptions/{parent_id}")
            if (UUID(raw["id"]) != parent_id or raw["periodicity"] != "MONTHLY"
                    or raw["clientUtm"]["utm_content"] != str(order_id)):
                raise ValueError("Subscription identity mismatch")
            status, subscription_status = raw["status"], raw.get("subscriptionStatus")
            if status not in STATES or (
                subscription_status is not None and subscription_status not in SUBSCRIPTION_STATES
            ):
                raise ValueError("Unexpected subscription status")
            if status == "COMPLETED":
                exact_amount(raw["receipt"], amount_kopecks)
            expiry = optional_timestamp(raw.get("expiredAt"))
            if subscription_status == "ACTIVE" and expiry is None:
                raise ValueError("Active subscription without expiry")
            renewals = []
            seen = set()
            for item in raw.get("recurrentPayments", []):
                renewal_id = UUID(item["id"])
                if renewal_id == parent_id or renewal_id in seen or item["status"] not in STATES:
                    raise ValueError("Invalid renewal reference")
                seen.add(renewal_id)
                renewals.append(RenewalReference(
                    renewal_id, item["status"], utc_timestamp(item["datetime"]),
                ))
            return SubscriptionSnapshot(
                parent_id, status, subscription_status, expiry, tuple(renewals),
            )
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise PaymentError("Lava subscription verification unavailable") from None

    def request_cancellation(self, parent_id: UUID, *, buyer_email: str) -> None:
        """Only for an owned subscription, using its original buyer email.

        A transport error is ambiguous; verify the parent status before retrying.
        """
        self.client.validate_email(buyer_email)
        try:
            response = self.client.http.delete(
                "/api/v1/subscriptions",
                params={"contractId": str(parent_id), "email": buyer_email},
            )
            if response.status_code != 204:
                raise ValueError("Cancellation not confirmed")
        except (httpx.HTTPError, ValueError):
            raise PaymentError("Lava subscription cancellation requires review") from None


def _valid_monthly_plan(row) -> bool:
    return bool(row and row["published"] and row["duration_days"] == 30
                and row["price_kopecks"] and row["price_kopecks"] > 0)


def bind_monthly_offers(engine, api: LavaRecurring, bindings: dict[int, UUID]) -> None:
    """Replace the entire configured catalog atomically after authenticated verification.

    This is an operator-only configuration action; no invoice or subscription is created.
    Snapshot the plan revision to fail closed when a local tariff changes.
    """
    if (not bindings or len(set(bindings.values())) != len(bindings)
            or any(type(plan_id) is not int or plan_id <= 0 for plan_id in bindings)
            or any(not isinstance(offer_id, UUID) for offer_id in bindings.values())):
        raise PaymentError("Invalid Lava monthly catalog")
    plan_ids = sorted(bindings)
    query = sa.select(plans).where(plans.c.id.in_(plan_ids)).order_by(plans.c.id)
    with engine.connect() as db:
        snapshots = {row["id"]: row for row in db.execute(query).mappings()}
    if set(snapshots) != set(bindings) or any(
        not _valid_monthly_plan(row) for row in snapshots.values()
    ):
        raise PaymentError("Published monthly tariff required")
    entries = {}
    for plan_id in plan_ids:
        row = snapshots[plan_id]
        checked = api.verify_monthly_offer(bindings[plan_id], row["price_kopecks"])
        entries[str(plan_id)] = {
            "offer_id": str(checked.id),
            "amount_kopecks": checked.amount_kopecks,
            "plan_revision": row["revision"],
        }
    value = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    if len(value) > 1000:
        raise PaymentError("Monthly catalog exceeds configuration limit")
    with engine.begin() as db:
        current = {row["id"]: row for row in db.execute(query.with_for_update()).mappings()}
        if set(current) != set(snapshots) or any(
            not _valid_monthly_plan(row)
            or row["revision"] != snapshots[plan_id]["revision"]
            or row["price_kopecks"] != snapshots[plan_id]["price_kopecks"]
            for plan_id, row in current.items()
        ):
            raise PaymentError("Tariff changed during Lava verification")
        db.execute(insert(settings).values(name=MONTHLY_OFFERS_SETTING, value=value)
                   .on_conflict_do_update(index_elements=[settings.c.name], set_={"value": value}))


def monthly_offer_binding(engine, plan_id: int, revision: int) -> MonthlyOffer:
    """Resolve a current local binding; no provider call for catalog rendering."""
    with engine.connect() as db:
        row = db.execute(sa.select(plans).where(plans.c.id == plan_id)).mappings().one_or_none()
        raw = db.scalar(sa.select(settings.c.value).where(
            settings.c.name == MONTHLY_OFFERS_SETTING,
        ))
    try:
        entry = json.loads(raw)[str(plan_id)]
        if (not _valid_monthly_plan(row) or row["revision"] != revision
                or entry["plan_revision"] != revision
                or entry["amount_kopecks"] != row["price_kopecks"]):
            raise ValueError("Stale offer binding")
        offer_id = UUID(entry["offer_id"])
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PaymentError("Monthly offer unavailable or stale") from None
    return MonthlyOffer(offer_id, row["price_kopecks"])


def configured_monthly_offer(engine, api: LavaRecurring, plan_id: int,
                             revision: int, *, order_id: UUID | None = None) -> MonthlyOffer:
    """Resolve and reverify the explicitly configured fixed-price offer."""
    try:
        offer = monthly_offer_binding(engine, plan_id, revision)
    except PaymentError:
        event(order_id, "monthly_offer_binding", "missing_or_stale", warning=True)
        raise
    return api.verify_monthly_offer(offer.id, offer.amount_kopecks, order_id=order_id)


def main() -> None:
    """Run only as an authorized operator with the existing protected payment environment."""
    import argparse

    parser = argparse.ArgumentParser(description="Verify and bind Lava monthly offers; no charges")
    parser.add_argument("binding", nargs="+", help="PLAN_ID=OFFER_UUID (complete catalog)")
    args = parser.parse_args()
    client = engine = None
    try:
        bindings = {}
        for item in args.binding:
            plan_id, offer_id = item.split("=", 1)
            key = int(plan_id)
            if key in bindings:
                raise ValueError("Duplicate plan")
            bindings[key] = UUID(offer_id)
        engine = sa.create_engine(os.environ["DATABASE_URL"], hide_parameters=True)
        client = LavaTop(os.environ["LAVA_API_KEY"])
        bind_monthly_offers(engine, LavaRecurring(client), bindings)
        print(f"Verified and stored {len(bindings)} monthly offer bindings; no charges")
    except (PaymentError, ValueError, KeyError, sa.exc.SQLAlchemyError):
        log.error("Lava monthly catalog verification failed; no catalog update")
        raise SystemExit(1) from None
    finally:
        if client is not None:
            client.http.close()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    main()
