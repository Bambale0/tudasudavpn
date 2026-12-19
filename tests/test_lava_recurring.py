import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from tudasudavpn.lava_recurring import LavaRecurring, MonthlyOffer
from tudasudavpn.lava_top import AmbiguousInvoice, LavaTop
from tudasudavpn.payments import PaymentError


def test_monthly_checkout_requires_subscription_offer_with_exact_price_and_no_dynamic_amount():
    offer_id, order_id, parent_id = uuid4(), uuid4(), uuid4()
    product = {"type": "DIGITAL_PRODUCT", "offers": [{
        "id": str(offer_id), "prices": [
            {"currency": "RUB", "periodicity": "MONTHLY", "amount": 100},
        ],
    }]}
    calls = []

    def remote(request):
        calls.append(request.method)
        if request.method == "GET":
            assert request.url.path == "/api/v2/products"
            return httpx.Response(200, json={"items": [product]})
        assert request.url.path == "/api/v3/invoice"
        body = json.loads(request.content)
        assert body["periodicity"] == "MONTHLY" and "amount" not in body
        assert body["paymentMethod"] == "CARD" and body["paymentProvider"] == "SMART_GLOCAL"
        assert body["offerId"] == str(offer_id)
        assert body["clientUtm"]["utm_content"] == str(order_id)
        return httpx.Response(201, json={
            "id": str(parent_id), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    api = LavaRecurring(client)
    try:
        args = {
            "order_id": order_id, "offer": MonthlyOffer(offer_id, 10000),
            "email": "buyer@example.invalid", "return_url": "https://shop.example.invalid",
        }
        with pytest.raises(PaymentError):
            api.create_initial_checkout(**args)
        product["type"] = "SUBSCRIPTION"
        product["offers"][0]["prices"][0]["amount"] = 101
        with pytest.raises(PaymentError):
            api.create_initial_checkout(**args)
        assert calls == ["GET", "GET"]
        product["offers"][0]["prices"][0]["amount"] = 100
        assert api.create_initial_checkout(**args).id == parent_id
        assert calls == ["GET", "GET", "GET", "POST"]
    finally:
        client.http.close()


def test_subscription_parent_and_each_renewal_must_match_provider_identity_amount_and_period():
    order_id, parent_id, child_id = uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(days=31)
    receipt = {"currency": "RUB", "amount": 3000}
    first = {
        "id": str(parent_id), "type": "SUBSCRIPTION_FIRST_INVOICE",
        "status": "COMPLETED", "datetime": now.isoformat(),
        "clientUtm": {"utm_content": str(order_id)}, "receipt": receipt,
        "subscriptionDetails": {"expiredAt": expiry.isoformat()},
    }
    child = dict(first, id=str(child_id), type="SUBSCRIPTION_RENEWAL",
                 parentInvoice={"id": str(parent_id)})
    sub = {
        "id": str(parent_id), "periodicity": "MONTHLY", "status": "COMPLETED",
        "subscriptionStatus": "ACTIVE", "expiredAt": expiry.isoformat(),
        "receipt": receipt, "clientUtm": {"utm_content": str(order_id)},
        "recurrentPayments": [
            {"id": str(child_id), "status": "COMPLETED", "datetime": now.isoformat()},
        ],
    }
    delete_calls = []

    def remote(request):
        if request.method == "DELETE":
            assert request.url.path == "/api/v1/subscriptions"
            assert request.url.params["contractId"] == str(parent_id)
            delete_calls.append(request.method)
            sub["subscriptionStatus"] = "CANCELLED"
            return httpx.Response(204)
        if request.url.path == f"/api/v1/subscriptions/{parent_id}":
            return httpx.Response(200, json=sub)
        if request.url.path == f"/api/v2/invoices/{parent_id}":
            return httpx.Response(200, json=first)
        return httpx.Response(200, json=child)

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    api = LavaRecurring(client)
    try:
        assert api.get_initial_invoice(
            parent_id, order_id=order_id, amount_kopecks=300000,
        ).expires_at == expiry
        snapshot = api.get_subscription(parent_id, order_id=order_id, amount_kopecks=300000)
        assert snapshot.renewals[0].id == child_id
        assert api.get_renewal_invoice(
            child_id, parent_id=parent_id, amount_kopecks=300000,
        ).amount_kopecks == 300000
        with pytest.raises(PaymentError):
            api.get_renewal_invoice(child_id, parent_id=uuid4(), amount_kopecks=300000)
        with pytest.raises(PaymentError):
            api.get_renewal_invoice(child_id, parent_id=parent_id, amount_kopecks=100)
        with pytest.raises(PaymentError):
            client.get_invoice(parent_id, order_id=order_id)
        with pytest.raises(PaymentError):
            api.get_subscription(parent_id, order_id=uuid4(), amount_kopecks=300000)
        child["subscriptionDetails"] = {}
        with pytest.raises(PaymentError):
            api.get_renewal_invoice(child_id, parent_id=parent_id, amount_kopecks=300000)
        api.request_cancellation(parent_id, buyer_email="buyer@example.invalid")
        assert api.get_subscription(
            parent_id, order_id=order_id, amount_kopecks=300000,
        ).subscription_status == "CANCELLED"
        assert delete_calls == ["DELETE"]
    finally:
        client.http.close()


def test_ambiguous_subscription_post_is_not_replayed_and_history_filters_initial_type():
    order_id, parent_id, offer_id = uuid4(), uuid4(), uuid4()
    calls = []

    def remote(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("synthetic")
        if request.url.path == "/api/v2/products":
            return httpx.Response(200, json={"items": [{
                "type": "SUBSCRIPTION", "offers": [{
                    "id": str(offer_id), "prices": [
                        {"currency": "RUB", "periodicity": "MONTHLY", "amount": 100},
                    ],
                }],
            }]})
        assert request.url.params["invoiceTypes"] == "SUBSCRIPTION_FIRST_INVOICE"
        return httpx.Response(200, json={
            "page": 1, "size": 50, "total": 1,
            "items": [{
                "id": str(parent_id), "type": "SUBSCRIPTION_FIRST_INVOICE",
                "clientUtm": {"utm_content": str(order_id)},
            }],
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    api = LavaRecurring(client)
    try:
        with pytest.raises(AmbiguousInvoice):
            api.create_initial_checkout(
                order_id=order_id, offer=MonthlyOffer(offer_id, 10000),
                email="buyer@example.invalid", return_url="https://shop.example.invalid",
            )
        now = datetime.now(timezone.utc)
        assert api.find_initial_invoice(
            order_id, since=now - timedelta(minutes=5), until=now,
        ) == parent_id
        assert calls == ["GET", "POST", "GET"]
    finally:
        client.http.close()


def test_monthly_invoice_failure_logs_safe_order_stage_and_http_status(caplog):
    order_id, offer_id = uuid4(), uuid4()
    calls = []

    def remote(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(422, json={"message": "buyer+private@example.invalid"})
        return httpx.Response(200, json={"items": [{
            "type": "SUBSCRIPTION", "offers": [{
                "id": str(offer_id), "prices": [
                    {"currency": "RUB", "periodicity": "MONTHLY", "amount": 100},
                ],
            }],
        }]})

    client = LavaTop("private-api-key", transport=httpx.MockTransport(remote))
    with client.http, pytest.raises(AmbiguousInvoice):
        LavaRecurring(client).create_initial_checkout(
            order_id=order_id, offer=MonthlyOffer(offer_id, 10000),
            email="buyer+private@example.invalid", return_url="https://private-url.invalid",
        )
    assert calls == ["GET", "POST"]
    assert f"order_id={order_id}" in caplog.text
    assert "stage=monthly_invoice_post" in caplog.text
    assert "reason=http_rejected http_status=422" in caplog.text
    for private in ("buyer+private@example.invalid", "private-api-key", "private-url.invalid"):
        assert private not in caplog.text
