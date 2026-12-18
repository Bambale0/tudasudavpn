import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from tudasudavpn.lava_top import AmbiguousInvoice, LavaTop
from tudasudavpn.payments import PaymentError


def test_dynamic_rub_invoice_keeps_exact_amount_and_order_reference():
    order, offer, invoice = uuid4(), uuid4(), uuid4()

    def gateway(request):
        assert request.url.host == "gate.lava.top"
        assert request.url.path == "/api/v3/invoice"
        assert request.headers["X-Api-Key"] == "synthetic"
        assert request.method == "POST"
        assert b'"amount":1000.01' in request.content
        body = json.loads(request.content)
        assert body["currency"] == "RUB"
        assert body["offerId"] == str(offer)
        assert body["periodicity"] == "ONE_TIME"
        assert body["clientUtm"]["utm_content"] == str(order)
        return httpx.Response(201, json={
            "id": str(invoice), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(gateway))
    with client.http:
        result = client.create_invoice(
            order_id=order, offer_id=offer, email="buyer@example.invalid",
            amount_kopecks=100001, return_url="https://shop.example.invalid",
        )
    assert result.id == invoice
    assert result.status == "new"


def test_ambiguous_creation_is_never_retried_or_logged_with_secret():
    requests = []

    def gateway(request):
        requests.append(request)
        raise httpx.ReadTimeout("synthetic-private-data")

    client = LavaTop("synthetic", transport=httpx.MockTransport(gateway))
    with client.http, pytest.raises(AmbiguousInvoice) as error:
        client.create_invoice(
            order_id=uuid4(), offer_id=uuid4(), email="buyer@example.invalid",
            amount_kopecks=100000, return_url="https://shop.example.invalid",
        )
    assert len(requests) == 1
    assert "synthetic-private-data" not in str(error.value)


@pytest.mark.parametrize("overrides", [
    {"type": "SUBSCRIPTION_RENEWAL"},
    {"status": "unknown"},
    {"id": str(uuid4())},
    {"clientUtm": {"utm_content": str(uuid4())}},
    {"receipt": {"amount": 1000, "currency": "USD"}},
    {"receipt": {"amount": 1000.001, "currency": "RUB"}},
    {"receipt": {"amount": True, "currency": "RUB"}},
    {"receipt": {"amount": -1, "currency": "RUB"}},
    {"receipt": None},
])
def test_invoice_lookup_rejects_mismatched_or_unverifiable_state(overrides):
    order, invoice = uuid4(), uuid4()
    body = {
        "id": str(invoice), "type": "INVOICE", "status": "COMPLETED",
        "clientUtm": {"utm_content": str(order)},
        "receipt": {"amount": 1000.01, "currency": "RUB"},
    }
    body.update(overrides)
    client = LavaTop("synthetic", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=body),
    ))
    with client.http, pytest.raises(PaymentError):
        client.get_invoice(invoice, order_id=order)


def test_authenticated_lookup_returns_exact_minor_units_not_a_grant():
    order, invoice = uuid4(), uuid4()

    def gateway(request):
        assert request.method == "GET"
        assert request.url.path == f"/api/v2/invoices/{invoice}"
        return httpx.Response(200, json={
            "id": str(invoice), "type": "INVOICE", "status": "COMPLETED",
            "clientUtm": {"utm_content": str(order)},
            "receipt": {"amount": 1000.01, "currency": "RUB"},
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(gateway))
    with client.http:
        result = client.get_invoice(invoice, order_id=order)
    assert result.id == invoice
    assert result.status == "COMPLETED"
    assert result.amount_kopecks == 100001


def test_automatic_history_scan_does_not_start_after_deadline():
    now = datetime.now(timezone.utc)
    calls = []

    def remote(request):
        calls.append(request)
        return httpx.Response(200, json={"items": [], "total": 0, "page": 1})

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    with client.http, pytest.raises(PaymentError):
        client.find_invoice(uuid4(), since=now - timedelta(minutes=5), until=now,
                            deadline=now)
    assert calls == []
