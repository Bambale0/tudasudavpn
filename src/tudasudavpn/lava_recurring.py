"""Verified Lava subscription API contract. No automatic charge or VPN grant here."""

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import httpx

from tudasudavpn.lava_top import AmbiguousInvoice, CreatedInvoice, LavaTop, receipt_amount
from tudasudavpn.payments import PaymentError, https_url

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

    def verify_monthly_offer(self, offer_id: UUID, amount_kopecks: int) -> MonthlyOffer:
        """Reject a one-time product, missing offer or any fixed-price mismatch."""
        try:
            raw = self._read_json("/api/v2/products", params={"feedVisibility": "ALL"})
            matches = []
            for product in raw["items"]:
                for offer in product.get("offers", []):
                    if UUID(offer["id"]) == offer_id:
                        matches.append((product, offer))
            if len(matches) != 1 or matches[0][0]["type"] != "SUBSCRIPTION":
                raise ValueError("Not a subscription offer")
            prices = [
                p for p in matches[0][1]["prices"]
                if p.get("currency") == "RUB" and p.get("periodicity") == "MONTHLY"
            ]
            if len(prices) != 1:
                raise ValueError("Missing or ambiguous monthly RUB price")
            return MonthlyOffer(offer_id, exact_amount(prices[0], amount_kopecks))
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise PaymentError("Lava monthly offer not verified") from None

    def create_initial_checkout(
        self, *, order_id: UUID, offer: MonthlyOffer, email: str, return_url: str,
    ) -> CreatedInvoice:
        """Fixed-price subscription invoice; call once only after the durable claim."""
        self.client.validate_email(email)
        checked = self.verify_monthly_offer(offer.id, offer.amount_kopecks)
        if len(return_url) > 512:
            raise ValueError("Invalid return URL")
        return_url = https_url(return_url)
        # Dynamic amount is not supported for subscription products.
        body = {
            "email": email, "offerId": str(checked.id), "currency": "RUB",
            "periodicity": "MONTHLY", "buyerLanguage": "RU",
            "clientUtm": {"utm_content": str(order_id)},
            "successful_return_url": return_url,
            "failure_return_url": return_url,
            "cancel_return_url": return_url,
        }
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
            return CreatedInvoice(UUID(raw["id"]), status, https_url(url) if url else None)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise AmbiguousInvoice("Lava subscription creation requires reconciliation") from None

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
