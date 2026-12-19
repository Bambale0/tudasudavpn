"""Lava.top contract transport; no entitlement writes or automatic POST retries."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

import httpx

from tudasudavpn.lava_diagnostics import event, upstream_failure
from tudasudavpn.payments import PaymentError, https_url, rub_text


class AmbiguousInvoice(PaymentError):
    """The create request may have succeeded. Reconcile before another POST."""


@dataclass(frozen=True)
class CreatedInvoice:
    id: UUID
    status: str
    checkout_url: str | None = field(repr=False)


@dataclass(frozen=True)
class InvoiceObservation:
    id: UUID
    status: str
    amount_kopecks: int | None


def receipt_amount(raw) -> int:
    if not isinstance(raw, dict) or raw.get("currency") != "RUB":
        raise ValueError("Invalid receipt currency")
    amount = raw["amount"]
    if not isinstance(amount, (str, Decimal)) or not re.fullmatch(
        r"[0-9]{1,17}(?:\.[0-9]{1,2})?", str(amount),
    ):
        raise ValueError("Invalid receipt amount")
    amount = Decimal(amount)
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Invalid receipt amount")
    if amount > Decimal(2**63 - 1) / 100:
        raise ValueError("Invalid receipt amount")
    minor = amount * 100
    if minor != minor.to_integral_value():
        raise ValueError("Invalid receipt precision")
    return int(minor)


# Documented RUB routes; do not silently fall back to another payment method.
RUB_PAYMENT_PROVIDERS = {"CARD": "SMART_GLOCAL", "SBP": "PAY2ME"}


class LavaTop:
    """One-time RUB invoices, using the documented v3 POST and v2 GET APIs.

    An operator-configured merchant and approved dynamic-price offer are required.
    Never use a successful return URL as proof of payment.
    """

    def __init__(self, api_key: str, *, transport=None):
        if not api_key or any(not 33 <= ord(c) <= 126 for c in api_key):
            raise ValueError("Lava API key required")
        self.http = httpx.Client(
            base_url="https://gate.lava.top",
            headers={"X-Api-Key": api_key, "Accept": "application/json"},
            timeout=30, follow_redirects=False, trust_env=False, transport=transport,
        )

    @staticmethod
    def validate_email(email: str) -> None:
        if (not isinstance(email, str) or not 3 <= len(email) <= 254
                or not re.fullmatch(r"[^\s@]+@[^\s@]+", email)
                or any(ord(char) < 33 or ord(char) == 127 for char in email)):
            raise ValueError("Invalid buyer email")

    def create_invoice(
        self, *, order_id: UUID, offer_id: UUID, email: str,
        amount_kopecks: int, return_url: str, payment_method: str = "CARD",
    ) -> CreatedInvoice:
        self.validate_email(email)
        if payment_method not in RUB_PAYMENT_PROVIDERS:
            raise ValueError("Invalid payment method")
        if type(amount_kopecks) is not int or not 0 < amount_kopecks < 2**63:
            raise ValueError("Invalid checkout terms")
        if len(return_url) > 512:
            raise ValueError("Invalid return URL")
        return_url = https_url(return_url)
        body = {
            "email": email, "offerId": str(offer_id), "currency": "RUB",
            "periodicity": "ONE_TIME", "buyerLanguage": "RU",
            "paymentProvider": RUB_PAYMENT_PROVIDERS[payment_method],
            "paymentMethod": payment_method,
            "clientUtm": {"utm_content": str(order_id)},
            "successful_return_url": return_url,
            "failure_return_url": return_url,
            "cancel_return_url": return_url,
        }
        # Encode the numeric amount exactly, without a binary floating-point conversion.
        payload = json.dumps(body, separators=(",", ":"))[:-1] + (
            ',"amount":' + rub_text(amount_kopecks) + "}"
        )
        event(order_id, "invoice_post", "started")
        try:
            response = self.http.post(
                "/api/v3/invoice", content=payload,
                headers={"Content-Type": "application/json"},
            )
            response.raise_for_status()
            raw = response.json()
            status = raw["status"]
            if status not in {"new", "in-progress", "completed", "failed", "cancelled"}:
                raise ValueError("Unexpected invoice type")
            url = raw.get("paymentUrl")
            if status in {"new", "in-progress"} and not url:
                raise ValueError("Pending invoice without checkout")
            invoice = CreatedInvoice(UUID(raw["id"]), status, https_url(url) if url else None)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
            upstream_failure(order_id, "invoice_post", exc)
            # No documented idempotency guarantee: a timeout is never a reason to retry POST.
            raise AmbiguousInvoice("Lava invoice creation requires reconciliation") from None
        event(order_id, "invoice_post", status)
        return invoice

    def get_invoice(self, invoice_id: UUID, *, order_id: UUID) -> InvoiceObservation:
        try:
            response = self.http.get(f"/api/v2/invoices/{invoice_id}")
            response.raise_for_status()
            raw = json.loads(response.content, parse_float=Decimal, parse_int=Decimal)
            if (UUID(raw["id"]) != invoice_id or raw["type"] != "INVOICE"
                    or raw["clientUtm"]["utm_content"] != str(order_id)):
                raise ValueError("Invoice identity mismatch")
            status = raw["status"]
            if status not in {"NEW", "IN_PROGRESS", "COMPLETED", "FAILED"}:
                raise ValueError("Unexpected invoice state")
            amount = None
            if status == "COMPLETED":
                amount = receipt_amount(raw["receipt"])
            return InvoiceObservation(invoice_id, status, amount)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise PaymentError("Lava invoice verification unavailable") from None


    def find_invoice(
        self, order_id: UUID, *, since: datetime, until: datetime,
        deadline: datetime | None = None, invoice_type: str = "INVOICE",
    ) -> UUID | None:
        """Recover a lost POST result, never use a partial or ambiguous history scan."""
        if invoice_type not in {"INVOICE", "SUBSCRIPTION_FIRST_INVOICE"}:
            raise ValueError("Unsupported initial invoice type")
        found: set[UUID] = set()
        seen: set[UUID] = set()
        expected_total = None
        try:
            for page in range(1, 11):
                if deadline is not None and datetime.now(timezone.utc) >= deadline:
                    raise ValueError("Automatic invoice history window expired")
                response = self.http.get("/api/v2/invoices", params=[
                    ("beginDate", since.isoformat()), ("endDate", until.isoformat()),
                    ("currencies", "RUB"), ("invoiceTypes", invoice_type),
                    *[("invoiceStatuses", status) for status in (
                        "NEW", "IN_PROGRESS", "COMPLETED", "FAILED",
                    )],
                    ("page", str(page)), ("size", "50"),
                ])
                response.raise_for_status()
                raw = response.json()
                items, total = raw["items"], raw["total"]
                if (raw["page"] != page or type(total) is not int or total < 0
                        or not isinstance(items, list)):
                    raise ValueError("Invalid invoice page")
                if expected_total is not None and total != expected_total:
                    raise ValueError("Invoice history changed during scan")
                expected_total = total
                for item in items:
                    invoice_id = UUID(item["id"])
                    if invoice_id in seen:
                        raise ValueError("Repeated invoice")
                    seen.add(invoice_id)
                    if ((item.get("clientUtm") or {}).get("utm_content") == str(order_id)
                            and item.get("type") == invoice_type):
                        found.add(invoice_id)
                if len(seen) == total:
                    if len(found) > 1:
                        raise ValueError("Ambiguous invoice identity")
                    return next(iter(found), None)
                if not items or len(seen) > total:
                    raise ValueError("Incomplete invoice history")
            raise ValueError("Invoice history scan limit")
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            raise PaymentError("Lava invoice history requires reconciliation") from None
