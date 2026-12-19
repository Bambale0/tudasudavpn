import json
import os
import re
import time
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey

from tudasudavpn.bot import parse_rub
from tudasudavpn.bot_store import metadata, plans, settings, users
from tudasudavpn.checkout import (
    TELEGRAM_ISSUER,
    CheckoutSettings,
    telegram_login,
)
from tudasudavpn.checkout import create_app as checkout_app
from tudasudavpn.lava_billing import LavaBilling, attempts, buyer_emails
from tudasudavpn.lava_recurring import (
    MONTHLY_OFFERS_SETTING,
    LavaRecurring,
    bind_monthly_offers,
    configured_monthly_offer,
)
from tudasudavpn.lava_top import LavaTop
from tudasudavpn.payment_api import create_app
from tudasudavpn.payments import (
    Billing,
    OrderConflict,
    PaymentError,
    YooKassa,
    new_order_provider,
    orders,
    outbox,
    refund_observations,
)
from tudasudavpn.promotions import promotions


class Gateway:
    def __init__(self):
        self.id = uuid4()
        self.status = "pending"
        self.order = None
        self.amount = "990.00"
        self.expected_amount = "990.00"
        self.test = True
        self.keys = []
        self.timeout = False
        self.refund_id = uuid4()
        self.refund_amount = "500.00"
        self.refunded = "0.00"

    def __call__(self, request):
        if request.url.path.endswith(f"/refunds/{self.refund_id}"):
            return httpx.Response(200, json={
                "id": str(self.refund_id), "payment_id": str(self.id), "status": "succeeded",
                "amount": {"value": self.refund_amount, "currency": "RUB"},
            })
        if request.method == "POST":
            self.keys.append(request.headers["Idempotence-Key"])
            payload = json.loads(request.content)
            assert payload["amount"] == {"value": self.expected_amount, "currency": "RUB"}
            self.order = payload["metadata"]["order_id"]
            if self.timeout:
                raise httpx.ReadTimeout("synthetic timeout")
        return httpx.Response(200, json={
            "id": str(self.id), "status": self.status, "paid": self.status == "succeeded",
            "test": self.test, "amount": {"value": self.amount, "currency": "RUB"},
            "refunded_amount": {"value": self.refunded, "currency": "RUB"},
            "metadata": {"order_id": self.order},
            "confirmation": {"confirmation_url": "https://checkout.example.invalid"},
        })


@pytest.fixture
def setup():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")
    engine = sa.create_engine(url, hide_parameters=True)
    schema = f"payment_test_{uuid4().hex}"
    isolated = engine.execution_options(schema_translate_map={None: schema})
    gateway = Gateway()
    provider = YooKassa("test", "test_synthetic", transport=httpx.MockTransport(gateway))
    try:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema(schema))
        metadata.create_all(isolated)
        with isolated.begin() as db:
            db.execute(users.insert().values(id=123))
            plan_id = db.execute(plans.insert().values(
                name="Test", duration_days=30, price_stars=100,
                price_kopecks=99000, published=True,
            ).returning(plans.c.id)).scalar_one()
        billing = Billing(isolated, provider)
        order_id = uuid4()
        billing.create_order(order_id, 123, plan_id, 1, "https://shop.example.invalid")
        yield billing, gateway, order_id, plan_id
    finally:
        provider.http.close()
        with engine.begin() as db:
            db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def test_timeout_retry_snapshot_and_duplicate_webhook(setup):
    billing, gateway, order_id, plan_id = setup
    gateway.timeout = True
    with pytest.raises(PaymentError):
        billing.reconcile(order_id)
    gateway.timeout = False
    with billing.engine.begin() as db:
        db.execute(plans.update().where(plans.c.id == plan_id).values(
            price_kopecks=199000, revision=2,
        ))
    row = billing.reconcile(order_id)
    assert row["status"] == "pending" and row["amount_kopecks"] == 99000
    assert gateway.keys == [str(order_id), str(order_id)]
    gateway.status = "succeeded"
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: billing.verify_notification(gateway.id), range(2)))
    with billing.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
    assert billing.order(order_id)["status"] == "paid"
    gateway.status = "pending"
    billing.verify_notification(gateway.id)
    assert billing.order(order_id)["status"] == "paid"


def test_webhook_claim_not_authoritative(setup):
    billing, gateway, order_id, _ = setup
    billing.reconcile(order_id)
    client = TestClient(create_app(billing))
    payload = {"type": "notification", "event": "payment.succeeded",
               "object": {"id": str(gateway.id), "status": "succeeded"}}
    assert client.post("/v1/webhooks/yookassa", json=payload).status_code == 200
    assert billing.order(order_id)["status"] == "pending"
    gateway.status = "succeeded"
    gateway.amount = "1.00"
    assert client.post("/v1/webhooks/yookassa", json=payload).status_code == 503
    gateway.amount = "990.00"
    gateway.test = False
    assert client.post("/v1/webhooks/yookassa", json=payload).status_code == 503
    gateway.test = True
    assert client.post("/v1/webhooks/yookassa", json=payload).status_code == 200
    assert billing.order(order_id)["status"] == "paid"


def test_fresh_pending_orders_poll_soon_without_retrying_provider_failures_early(setup):
    billing, gateway, order_id, _ = setup
    before = datetime.now(timezone.utc)
    assert billing.run_due() == 1
    fresh = billing.order(order_id)
    assert fresh["status"] == "pending"
    assert timedelta(seconds=15) <= fresh["next_check"] - before < timedelta(seconds=30)
    assert billing.run_due() == 0

    with billing.engine.begin() as db:
        db.execute(orders.update().where(orders.c.id == order_id).values(next_check=sa.func.now()))
    gateway.test = False
    assert billing.run_due() == 1
    after_failure = billing.order(order_id)
    assert after_failure["status"] == "pending"
    assert after_failure["next_check"] > datetime.now(timezone.utc) + timedelta(minutes=4)
    assert billing.run_due() == 0

    gateway.test = True
    with billing.engine.begin() as db:
        db.execute(orders.update().where(orders.c.id == order_id).values(
            created_at=datetime.now(timezone.utc) - timedelta(minutes=16),
            next_check=sa.func.now(),
        ))
    assert billing.run_due() == 1
    assert billing.order(order_id)["next_check"] > datetime.now(timezone.utc) + timedelta(minutes=4)
    assert gateway.keys == [str(order_id)]


def test_old_unknown_charge_not_recreated(setup):
    billing, gateway, order_id, _ = setup
    with billing.engine.begin() as db:
        db.execute(orders.update().where(orders.c.id == order_id).values(
            created_at=datetime.now(timezone.utc) - timedelta(hours=24),
        ))
    assert billing.reconcile(order_id)["status"] == "review"
    assert not gateway.keys


def test_refund_webhook_and_poll_use_monotonic_provider_totals(setup):
    billing, gateway, order_id, _ = setup
    gateway.status = "succeeded"
    billing.reconcile(order_id)
    client = TestClient(create_app(billing))
    payload = {"type": "notification", "event": "refund.succeeded",
               "object": {"id": str(gateway.refund_id), "amount": {"value": "990.00"}}}
    path = "/v1/webhooks/yookassa"
    assert client.post(path, json=payload).status_code == 503
    gateway.refunded = "500.00"
    assert client.post(path, json=payload).status_code == 200
    assert client.post(path, json=payload).status_code == 200
    assert billing.order(order_id)["refunded_kopecks"] == 50000
    gateway.refunded = "991.00"
    assert client.post(path, json=payload).status_code == 503
    gateway.refunded = "990.00"
    with billing.engine.begin() as db:
        db.execute(orders.update().where(orders.c.id == order_id).values(
            next_check=sa.func.now(),
        ))
    assert billing.run_due() == 1
    gateway.refunded = "500.00"
    assert client.post(path, json=payload).status_code == 200
    assert billing.order(order_id)["refunded_kopecks"] == 99000
    with billing.engine.connect() as db:
        assert db.scalars(sa.select(refund_observations.c.total_kopecks).order_by(
            refund_observations.c.total_kopecks,
        )).all() == [50000, 99000]


def test_order_id_cannot_be_reused_for_another_user(setup):
    billing, _, order_id, plan_id = setup
    with pytest.raises(OrderConflict):
        billing.create_order(order_id, 456, plan_id, 1, "https://shop.example.invalid")


def test_promo_reservation_serializes_redemptions_and_preserves_quote(setup):
    billing, gateway, _, plan_id = setup
    with billing.engine.begin() as db:
        db.execute(users.insert().values(id=456))
        db.execute(promotions.insert().values(
            code="SAVE20", kind="percent", discount=20, bonus_days=5, max_orders=1, updated_by=999,
        ))
    promo_order_id = uuid4()
    return_url = "https://shop.example.invalid"

    def request(_):
        return billing.create_order(
            promo_order_id, 123, plan_id, 1, return_url, promo_code="save20",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, replay = list(pool.map(request, range(2)))
    assert first == replay
    assert (first["amount_kopecks"], first["discount_kopecks"], first["duration_days"]) == (
        79200, 19800, 35,
    )
    with pytest.raises(OrderConflict):
        billing.create_order(uuid4(), 456, plan_id, 1, return_url, promo_code="SAVE20")
    with pytest.raises(OrderConflict):
        billing.create_order(promo_order_id, 123, plan_id, 1, return_url)
    with billing.engine.begin() as db:
        db.execute(plans.update().where(plans.c.id == plan_id).values(
            price_kopecks=150000, revision=2,
        ))
    gateway.expected_amount = gateway.amount = "792.00"
    assert billing.reconcile(promo_order_id)["status"] == "pending"
    assert request(0)["amount_kopecks"] == 79200
    gateway.status = "canceled"
    billing.verify_notification(gateway.id)
    assert billing.create_order(
        uuid4(), 456, plan_id, 2, return_url, promo_code="SAVE20",
    )["amount_kopecks"] == 120000


@pytest.mark.parametrize("value,expected", [("990", 99000), ("990.01", 99001), ("0.1", 10)])
def test_rub_amount(value, expected):
    assert parse_rub(value) == expected


@pytest.mark.parametrize("value", ["0", "1.001", "-1", "1,23", "NaN"])
def test_invalid_rub_amount(value):
    with pytest.raises(ValueError):
        parse_rub(value)


def test_live_key_rejected_before_network():
    with pytest.raises(ValueError, match="test credentials"):
        YooKassa("test", "live_synthetic")


def test_live_mode_never_replays_test_or_other_shop_orders(setup):
    test_billing, gateway, test_order, plan_id = setup
    gateway.test = False
    live_provider = YooKassa(
        "live-shop", "live_synthetic", test_mode=False, transport=httpx.MockTransport(gateway),
    )
    live = Billing(test_billing.engine, live_provider)
    other_provider = YooKassa(
        "other-shop", "live_synthetic", test_mode=False, transport=httpx.MockTransport(gateway),
    )
    other = Billing(test_billing.engine, other_provider)
    try:
        assert live.order(test_order) is None
        assert live.reconcile(test_order) is None
        assert live.run_due() == 0
        assert gateway.keys == []
        with pytest.raises(OrderConflict):
            live.create_order(test_order, 123, plan_id, 1, "https://shop.example.invalid")
        live_order = uuid4()
        row = live.create_order(live_order, 123, plan_id, 1, "https://shop.example.invalid")
        assert row["provider_test"] is False
        assert row["provider_shop_id"] == "live-shop"
        assert test_billing.order(live_order) is None
        assert other.order(live_order) is None
        assert other.run_due() == 0
        assert other.reconcile(live_order) is None
        with pytest.raises(OrderConflict):
            other.create_order(live_order, 123, plan_id, 1, "https://shop.example.invalid")
        gateway.test = True
        with pytest.raises(PaymentError):
            live.reconcile(live_order)
        gateway.test = False
        gateway.status = "succeeded"
        assert live.reconcile(live_order)["status"] == "paid"
        assert gateway.keys == [str(live_order), str(live_order)]
        with live.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
        assert test_billing.order(test_order)["status"] == "creating"
    finally:
        live_provider.http.close()
        other_provider.http.close()


def test_explicit_mode_and_credentials_are_required(monkeypatch):
    from tudasudavpn.payments import payment_test_mode

    for key in ("YOOKASSA_MODE", "YOOKASSA_TEST_ENABLED", "YOOKASSA_LIVE_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    assert payment_test_mode() is True
    monkeypatch.setenv("YOOKASSA_MODE", "live")
    assert payment_test_mode() is False
    monkeypatch.setenv("YOOKASSA_MODE", "typo")
    with pytest.raises(ValueError):
        payment_test_mode()
    with pytest.raises(ValueError, match="live credentials"):
        YooKassa("live-shop", "test_synthetic", test_mode=False)


def test_wrong_provider_order_rejected_on_reconciliation(setup):
    billing, gateway, order_id, _ = setup
    billing.reconcile(order_id)
    gateway.order = str(uuid4())
    gateway.status = "succeeded"
    with pytest.raises(OrderConflict, match="order ID"):
        billing.reconcile(order_id)
    assert billing.order(order_id)["status"] == "pending"
    with billing.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 0


def test_hosted_checkout_binds_provider_order_to_verified_telegram_user(setup):
    billing, gateway, _, plan_id = setup
    settings = CheckoutSettings("https://store.example.invalid", "x" * 48, "99", "synthetic")
    login = telegram_login(settings)
    key = RSAKey.generate_key(parameters={"kid": "test-key"})
    claim = {"user": 123, "nonce": None, "challenge": None}

    def telegram(request):
        assert request.url.host == "oauth.telegram.org"
        if request.url.path == "/.well-known/jwks.json":
            return httpx.Response(200, json={"keys": [key.as_dict()]})
        assert request.url.path == "/token" and request.method == "POST"
        assert request.headers["Authorization"].startswith("Basic ")
        data = parse_qs(request.content.decode())
        assert data["redirect_uri"] == [f"{settings.origin}/auth/telegram/callback"]
        hashed = sha256(data["code_verifier"][0].encode()).digest()
        assert urlsafe_b64encode(hashed).decode().rstrip("=") == claim["challenge"]
        now = int(time.time())
        token = jwt.encode({"alg": "RS256", "kid": "test-key"}, {
            "iss": TELEGRAM_ISSUER, "aud": settings.telegram_client_id, "sub": "synthetic",
            "iat": now, "exp": now + 60, "nonce": claim["nonce"], "id": claim["user"],
        }, key)
        return httpx.Response(200, json={"id_token": token, "access_token": "unused",
                                        "token_type": "Bearer"})

    login.client_kwargs["transport"] = httpx.MockTransport(telegram)
    app = checkout_app(billing, settings, login)

    def sign_in(client, user_id, *, break_nonce=False):
        start = client.get("/auth/telegram")
        query = parse_qs(urlsplit(start.headers["location"]).query)
        assert query["code_challenge_method"] == ["S256"]
        cookie = start.headers["set-cookie"].lower()
        assert all(flag in cookie for flag in ("secure", "httponly", "samesite=lax"))
        claim.update(user=user_id, nonce="invalid" if break_nonce else query["nonce"][0],
                     challenge=query["code_challenge"][0])
        return client.get("/auth/telegram/callback", params={"state": query["state"][0],
                                                            "code": "synthetic"})

    customer = TestClient(app, base_url=settings.origin, follow_redirects=False)
    home = customer.get("/")
    assert "тот же аккаунт Telegram" in home.text
    missing = customer.get("/does-not-exist")
    assert missing.status_code == 404 and "Страница недоступна" in missing.text
    invalid = customer.post("/orders", data={"intent": "forged", "promo_code": "a" * 33})
    assert invalid.status_code == 422 and "Вернуться к тарифам" in invalid.text
    assert customer.post("/orders", data={"intent": "forged"}).status_code == 401
    assert sign_in(customer, 123, break_nonce=True).status_code == 400
    assert sign_in(customer, 123).status_code == 303
    catalog = customer.get("/")
    assert catalog.headers["cache-control"] == "no-store"
    intent, = re.findall(r'name="intent" value="([^"]+)"', catalog.text)
    assert customer.post("/orders", data={"intent": intent + "tampered"}).status_code == 403
    response = customer.post("/orders", data={"intent": intent, "user_id": 456, "amount": "1.00"})
    assert response.status_code == 303
    assert response.headers["location"] == "https://checkout.example.invalid"
    payment_order_id, = gateway.keys
    again = customer.post("/orders", data={"intent": intent})
    assert again.headers["location"] == response.headers["location"]
    assert gateway.keys == [payment_order_id]
    with billing.engine.connect() as db:
        order = db.execute(sa.select(orders).where(
            orders.c.return_url == f"{settings.origin}/orders/{payment_order_id}",
        )).mappings().one()
        assert (order["user_id"], order["plan_id"], order["amount_kopecks"]) == (
            123, plan_id, 99000,
        )
    assert "Ожидаем подтверждения" in customer.get(f"/orders/{payment_order_id}").text

    other = TestClient(app, base_url=settings.origin, follow_redirects=False)
    assert sign_in(other, 456).status_code == 303
    assert other.get(f"/orders/{payment_order_id}").status_code == 404
    assert other.post("/orders", data={"intent": intent}).status_code == 403

    gateway.status = "succeeded"
    billing.verify_notification(gateway.id)
    assert "Оплата подтверждена" in customer.get(f"/orders/{payment_order_id}").text
    gateway.refunded = "990.00"
    billing.verify_notification(gateway.id)
    assert "Платёж полностью возвращён" in customer.get(f"/orders/{payment_order_id}").text


def test_yookassa_cannot_reconcile_lava_orders_even_in_same_shop_scope(setup):
    billing, gateway, order_id, _ = setup
    with billing.engine.begin() as db:
        db.execute(orders.update().where(orders.c.id == order_id).values(
            provider_name="lava_top",
        ))
    assert billing.order(order_id) is None
    assert billing.reconcile(order_id) is None
    assert billing.run_due() == 0
    assert gateway.keys == []
    gateway.order = str(order_id)
    gateway.status = "succeeded"
    with pytest.raises(OrderConflict):
        billing.verify_notification(gateway.id)
    with billing.engine.connect() as db:
        assert db.scalar(sa.select(orders.c.status).where(orders.c.id == order_id)) == "creating"
        assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 0


def test_lava_first_check_after_15_seconds_and_stop_after_five_minutes(setup):
    yookassa, _, _, plan_id = setup
    order_id, invoice_id = uuid4(), uuid4()
    calls = []
    state = {"status": "IN_PROGRESS", "amount": "990.00"}

    def remote(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(201, json={
                "id": str(invoice_id), "status": "new",
                "paymentUrl": "https://checkout.example.invalid",
            })
        return httpx.Response(200, json={
            "id": str(invoice_id), "type": "INVOICE", "status": state["status"],
            "clientUtm": {"utm_content": str(order_id)},
            "receipt": {"amount": state["amount"], "currency": "RUB"},
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(yookassa.engine, client, "merchant", uuid4())
    try:
        lava.create_order(order_id, 123, plan_id, 1, "https://shop.example.invalid")
        assert lava.run_due() == 0
        order = lava.start_invoice(order_id, "buyer@example.invalid")
        assert order["status"] == "pending"
        with lava.engine.connect() as db:
            created = db.scalar(sa.select(attempts.c.invoice_created_at))
        assert order["next_check"] == created + timedelta(seconds=15)
        assert lava.run_due() == 0
        assert lava.manual_check(order_id, 123)["status"] == "pending"
        with pytest.raises(OrderConflict):
            lava.manual_check(order_id, 456)
        lava.start_invoice(order_id, "buyer@example.invalid")
        assert calls == ["POST"]
        with lava.engine.begin() as db:
            db.execute(orders.update().where(orders.c.id == order_id).values(
                next_check=sa.func.now() - timedelta(seconds=1),
            ))
        assert lava.run_due() == 1
        assert calls == ["POST", "GET"]
        assert lava.run_due() == 0
        with lava.engine.begin() as db:
            db.execute(attempts.update().where(attempts.c.order_id == order_id).values(
                invoice_created_at=sa.func.now() - timedelta(minutes=5, seconds=1),
            ))
            db.execute(orders.update().where(orders.c.id == order_id).values(
                next_check=sa.func.now() - timedelta(seconds=1),
            ))
        assert lava.run_due() == 0
        assert lava.order(order_id)["status"] == "review"
        assert calls == ["POST", "GET"]
        state["status"] = "COMPLETED"
        assert lava.manual_check(order_id, 123)["status"] == "paid"
        assert lava.manual_check(order_id, 123)["status"] == "paid"
        assert calls == ["POST", "GET", "GET"]
        with lava.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
        assert yookassa.order(order_id) is None
    finally:
        client.http.close()


def test_lava_recovers_lost_post_by_api_without_duplicate_invoice(setup):
    yookassa, _, _, plan_id = setup
    order_id, invoice_id, offer = uuid4(), uuid4(), uuid4()
    calls = []
    observed = {
        "id": str(invoice_id), "type": "INVOICE", "status": "COMPLETED",
        "clientUtm": {"utm_content": str(order_id)},
        "receipt": {"amount": "990.00", "currency": "RUB"},
    }

    def remote(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            raise httpx.ReadTimeout("lost response")
        if request.url.path == "/api/v2/invoices":
            return httpx.Response(200, json={
                "items": [observed], "total": 1, "page": 1, "size": 50,
            })
        return httpx.Response(200, json=observed)

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(yookassa.engine, client, "merchant", offer)
    try:
        lava.create_order(order_id, 123, plan_id, 1, "https://shop.example.invalid")
        assert lava.start_invoice(order_id, "buyer@example.invalid")["status"] == "review"
        # Another process must not retry the ambiguous POST.
        restarted = LavaBilling(yookassa.engine, client, "merchant", offer)
        restarted.start_invoice(order_id, "buyer@example.invalid")
        with lava.engine.begin() as db:
            db.execute(orders.update().where(orders.c.id == order_id).values(
                next_check=sa.func.now() - timedelta(seconds=1),
            ))
        assert restarted.run_due() == 1
        assert restarted.order(order_id)["status"] == "paid"
        assert restarted.order(order_id)["provider_id"] == invoice_id
        assert calls == [
            ("POST", "/api/v3/invoice"), ("GET", "/api/v2/invoices"),
            ("GET", f"/api/v2/invoices/{invoice_id}"),
        ]
        with lava.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
    finally:
        client.http.close()


def test_new_sales_provider_is_independent_of_legacy_reconciliation(monkeypatch):
    monkeypatch.delenv("PAYMENT_NEW_PROVIDER", raising=False)
    monkeypatch.setenv("LAVA_LIVE_ENABLED", "0")
    assert new_order_provider() == "yookassa"
    monkeypatch.setenv("LAVA_LIVE_ENABLED", "1")
    monkeypatch.setenv("YOOKASSA_LIVE_ENABLED", "1")
    assert new_order_provider() == "lava_top"
    monkeypatch.setenv("PAYMENT_NEW_PROVIDER", "lava_top")
    monkeypatch.setenv("LAVA_LIVE_ENABLED", "0")
    assert new_order_provider() == "lava_top"  # No silent fallback when disabled.
    monkeypatch.setenv("PAYMENT_NEW_PROVIDER", "invalid")
    with pytest.raises(ValueError):
        new_order_provider()


def test_lava_web_checkout_requires_email_and_never_recreates_invoice(setup):
    legacy, gateway, _, _ = setup
    invoice_id = uuid4()
    calls = []

    def remote(request):
        calls.append(request.method)
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body["amount"] == 990
        assert body["paymentMethod"] == "SBP"
        assert body["paymentProvider"] == "PAY2ME"
        assert body["email"] == "buyer@example.invalid"
        return httpx.Response(201, json={
            "id": str(invoice_id), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    class Login:
        user_id = 123

        async def authorize_access_token(self, _request):
            return {"userinfo": {"id": self.user_id}}

    with legacy.engine.begin() as db:
        db.execute(plans.insert().values(
            name="Admin-only smoke", duration_days=1, price_stars=1, price_kopecks=10000,
            published=True, admin_only=True,
        ))
    lava_client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(legacy.engine, lava_client, "merchant", uuid4(),
                       email_cipher=Fernet(Fernet.generate_key()))
    settings = CheckoutSettings(
        "https://store.example.invalid", "x" * 48, "99", "synthetic", frozenset({456}),
    )
    try:
        login = Login()
        app = checkout_app(lava, settings, login)
        customer = TestClient(app, base_url=settings.origin, follow_redirects=False)
        assert customer.get("/auth/telegram/callback").status_code == 303
        catalog = customer.get("/")
        assert "Lava.top" in catalog.text and "ЮKassa" not in catalog.text
        assert 'value="CARD"' in catalog.text and 'value="SBP"' in catalog.text
        assert "Admin-only smoke" not in catalog.text
        login.user_id = 456
        admin = TestClient(app, base_url=settings.origin, follow_redirects=False)
        assert admin.get("/auth/telegram/callback").status_code == 303
        assert "Admin-only smoke" in admin.get("/").text
        smoke_settings = CheckoutSettings(
            settings.origin, settings.session_key, "99", "synthetic", frozenset({456}), True,
        )
        smoke_app = checkout_app(lava, smoke_settings, login)
        smoke_admin = TestClient(smoke_app, base_url=settings.origin, follow_redirects=False)
        assert smoke_admin.get("/auth/telegram/callback").status_code == 303
        smoke_catalog = smoke_admin.get("/").text
        assert "Admin-only smoke" in smoke_catalog and "<h2>Test</h2>" not in smoke_catalog
        login.user_id = 123
        smoke_public = TestClient(smoke_app, base_url=settings.origin, follow_redirects=False)
        assert smoke_public.get("/auth/telegram/callback").status_code == 303
        assert 'name="intent"' not in smoke_public.get("/").text
        intent, = re.findall(r'name="intent" value="([^"]+)"', catalog.text)
        assert customer.post("/orders", data={"intent": intent}).status_code == 422
        assert not calls
        data = {"intent": intent, "email": "buyer@example.invalid", "payment_method": "SBP"}
        assert customer.post("/orders", data={
            "intent": intent, "email": data["email"],
        }).status_code == 422
        assert customer.post("/orders", data=dict(data, payment_method="BAD")).status_code == 422
        assert customer.post("/orders", data=dict(data, email="")).status_code == 422
        first = customer.post("/orders", data=data)
        assert first.headers["location"] == "https://checkout.example.invalid"
        assert customer.post("/orders", data=data).headers["location"] == (
            first.headers["location"]
        )
        assert customer.post("/orders", data=dict(data, payment_method="CARD")).status_code == 409
        assert calls == ["POST"] and not gateway.keys
        assert 'value="buyer@example.invalid"' in customer.get("/").text
        assert "buyer@example.invalid" not in admin.get("/").text
        with lava.engine.connect() as db:
            order_id = db.scalar(sa.select(orders.c.id).where(lava.scope()))
        status = customer.get(f"/orders/{order_id}")
        assert "Проверить оплату" in status.text
        assert calls == ["POST"]
        assert customer.post(f"/orders/{order_id}/check", data={
            "token": "forged",
        }).status_code == 403
        token, = re.findall(r'name="token" value="([^"]+)"', status.text)
        assert customer.post(f"/orders/{order_id}/check", data={"token": token}).status_code == 303
        assert calls == ["POST"]
    finally:
        lava_client.http.close()


def test_admin_only_tariff_checks_authorization_again_before_invoice(setup):
    legacy, _, _, plan_id = setup
    invoice_id, order_id = uuid4(), uuid4()
    calls = []

    def remote(request):
        calls.append(request.method)
        assert request.method == "POST"
        assert json.loads(request.content)["amount"] == 100
        return httpx.Response(201, json={
            "id": str(invoice_id), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    # Closed smoke must reject regular tariffs even for an administrator.
    with pytest.raises(OrderConflict):
        legacy.create_order(uuid4(), 123, plan_id, 1, "https://shop.example.invalid",
                            admin_access=True, admin_only_required=True)
    with legacy.engine.begin() as db:
        db.execute(plans.update().where(plans.c.id == plan_id).values(
            admin_only=True, price_kopecks=10000, duration_days=1,
        ))
    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(legacy.engine, client, "merchant", uuid4())
    try:
        args = (order_id, 123, plan_id, 1, "https://shop.example.invalid")
        with pytest.raises(OrderConflict):
            lava.create_order(*args)
        assert lava.create_order(*args, admin_access=True)["amount_kopecks"] == 10000
        with pytest.raises(OrderConflict):
            lava.create_order(*args)
        with pytest.raises(OrderConflict):
            lava.start_invoice(order_id, "buyer@example.invalid")
        assert not calls
        order = lava.start_invoice(order_id, "buyer@example.invalid", admin_access=True)
        assert order["status"] == "pending"
        assert calls == ["POST"]
    finally:
        client.http.close()



def test_lava_plain_email_lookup_is_scoped_and_expires_old_drafts(setup):
    legacy, _, _, plan_id = setup
    client = LavaTop("synthetic", transport=httpx.MockTransport(
        lambda request: pytest.fail("Lookup must not call Lava"),
    ))
    lava = LavaBilling(legacy.engine, client, "merchant", uuid4())
    url = "https://t.me/synthetic_bot"
    owner, other = 123, 456
    first, foreign, web, stale = (uuid4() for _ in range(4))
    try:
        with legacy.engine.begin() as db:
            db.execute(users.insert().values(id=other))
        for order_id, user_id, return_url in (
            (first, owner, url), (foreign, other, url),
            (web, owner, "https://shop.example.invalid"), (stale, owner, url),
        ):
            lava.create_order(order_id, user_id, plan_id, 1, return_url)
        with legacy.engine.begin() as db:
            db.execute(orders.update().where(orders.c.id == stale).values(
                created_at=sa.func.now() - timedelta(hours=1),
            ))

        def lookup(user_id, admin_access=False, admin_only_required=False):
            return lava.recent_bot_email_orders(
                user_id, url, admin_access=admin_access, admin_only_required=admin_only_required,
            )

        assert [row["id"] for row in lookup(owner)] == [first]
        assert [row["id"] for row in lookup(other)] == [foreign]
        assert not lookup(owner, admin_access=True, admin_only_required=True)
        with legacy.engine.begin() as db:
            db.execute(plans.update().where(plans.c.id == plan_id).values(admin_only=True))
        assert not lookup(owner)
        assert [row["id"] for row in lookup(owner, True, True)] == [first]
        with legacy.engine.begin() as db:
            db.execute(attempts.insert().values(order_id=first, offer_id=lava.offer))
            db.execute(orders.update().where(orders.c.id == first).values(status="review"))
        row, = lookup(owner, True, True)
        assert row["attempted"] and row["status"] == "review"
    finally:
        client.http.close()



def test_lava_buyer_email_is_encrypted_and_reused_without_duplicate_writes(setup):
    legacy, _, _, plan_id = setup
    invoice_id, order_id = uuid4(), uuid4()
    calls = []

    def remote(request):
        calls.append(request.method)
        return httpx.Response(201, json={
            "id": str(invoice_id), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    cipher = Fernet(Fernet.generate_key())
    lava = LavaBilling(legacy.engine, client, "merchant", uuid4(), email_cipher=cipher)
    try:
        assert lava.saved_email(123) is None
        lava.create_order(order_id, 123, plan_id, 1, "https://shop.example.invalid")
        with pytest.raises(ValueError):
            lava.start_invoice(order_id, "bad address")
        assert lava.saved_email(123) is None
        lava.start_invoice(order_id, "buyer@example.invalid")
        assert lava.saved_email(123) == "buyer@example.invalid"
        assert lava.saved_email(456) is None
        with lava.engine.connect() as db:
            ciphertext = db.scalar(sa.select(buyer_emails.c.encrypted_email))
        assert b"buyer@example.invalid" not in ciphertext
        assert cipher.decrypt(ciphertext) == b"123:buyer@example.invalid"
        lava.start_invoice(order_id, "other@example.invalid")
        assert lava.saved_email(123) == "buyer@example.invalid"
        assert calls == ["POST"]
    finally:
        client.http.close()


def test_lava_route_bound_to_order_and_retry_is_idempotent(setup):
    legacy, _, _, plan_id = setup
    routes = []

    def remote(request):
        assert request.method == "POST"
        body = json.loads(request.content)
        routes.append((body["paymentMethod"], body["paymentProvider"]))
        return httpx.Response(201, json={
            "id": str(uuid4()), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(legacy.engine, client, "merchant", uuid4())
    order_id = uuid4()
    try:
        args = (order_id, 123, plan_id, 1, "https://checkout.example.invalid/return")
        assert lava.create_order(*args, lava_payment_method="SBP")["lava_payment_method"] == "SBP"
        assert lava.create_order(*args, lava_payment_method="SBP")["id"] == order_id
        with pytest.raises(OrderConflict):
            lava.create_order(*args, lava_payment_method="CARD")
        with pytest.raises(OrderConflict):
            lava.create_order(uuid4(), *args[1:], lava_payment_method="BAD")
        first = lava.start_invoice(order_id, "buyer@example.invalid")
        second = lava.start_invoice(order_id, "buyer@example.invalid")
        assert first["provider_id"] == second["provider_id"]
        card_id = uuid4()
        lava.create_order(card_id, *args[1:], lava_payment_method="CARD")
        lava.start_invoice(card_id, "buyer@example.invalid")
        old_id = uuid4()
        lava.create_order(old_id, *args[1:])
        lava.start_invoice(old_id, "buyer@example.invalid")
        assert routes == [("SBP", "PAY2ME"), ("CARD", "SMART_GLOCAL"), ("CARD", "SMART_GLOCAL")]
    finally:
        client.http.close()


def test_lava_monthly_catalog_binding_is_exact_atomic_and_revision_bound(setup):
    legacy, _, _, plan_id = setup
    first, second = uuid4(), uuid4()
    with legacy.engine.begin() as db:
        other_id = db.execute(plans.insert().values(
            name="Other", duration_days=30, price_stars=100, price_kopecks=100000,
            published=True,
        ).returning(plans.c.id)).scalar_one()
    prices = {first: 990, second: 1000}
    calls = []

    def remote(request):
        calls.append(request.method)
        assert request.method == "GET"
        return httpx.Response(200, json={"items": [{
            "type": "SUBSCRIPTION", "offers": [{
                "id": str(key), "prices": [{
                    "currency": "RUB", "periodicity": "MONTHLY", "amount": amount,
                }],
            } for key, amount in prices.items()],
        }]})

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    api = LavaRecurring(client)
    try:
        with pytest.raises(PaymentError):
            configured_monthly_offer(legacy.engine, api, plan_id, 1)
        bindings = {plan_id: first, other_id: second}
        bind_monthly_offers(legacy.engine, api, bindings)
        assert configured_monthly_offer(legacy.engine, api, plan_id, 1).id == first
        with legacy.engine.connect() as db:
            before = db.scalar(sa.select(settings.c.value).where(
                settings.c.name == MONTHLY_OFFERS_SETTING,
            ))
        prices[second] = 1001
        with pytest.raises(PaymentError):
            bind_monthly_offers(legacy.engine, api, bindings)
        with legacy.engine.connect() as db:
            assert db.scalar(sa.select(settings.c.value).where(
                settings.c.name == MONTHLY_OFFERS_SETTING,
            )) == before
        with pytest.raises(PaymentError):
            configured_monthly_offer(legacy.engine, api, other_id, 1)
        with legacy.engine.begin() as db:
            db.execute(plans.update().where(plans.c.id == plan_id).values(revision=2))
        with pytest.raises(PaymentError):
            configured_monthly_offer(legacy.engine, api, plan_id, 1)
        with pytest.raises(PaymentError):
            configured_monthly_offer(legacy.engine, api, plan_id, 2)
        assert calls and set(calls) == {"GET"}
    finally:
        client.http.close()


def test_monthly_web_checkout_explicit_consent_and_csrf_cancellation(setup):
    legacy, _, _, plan_id = setup
    offer_id, parent_id = uuid4(), uuid4()
    post_count = []
    deleted = []
    parent_order = None
    canceled = False

    def remote(request):
        nonlocal parent_order, canceled
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["periodicity"] == "MONTHLY" and "amount" not in body
            parent_order = body["clientUtm"]["utm_content"]
            post_count.append(parent_order)
            return httpx.Response(201, json={
                "id": str(parent_id), "status": "new",
                "paymentUrl": "https://checkout.example.invalid",
            })
        if request.method == "DELETE":
            deleted.append(request.url.params["contractId"])
            canceled = True
            return httpx.Response(204)
        if request.url.path == "/api/v2/products":
            return httpx.Response(200, json={"items": [{
                "type": "SUBSCRIPTION", "offers": [{
                    "id": str(offer_id), "prices": [
                        {"currency": "RUB", "periodicity": "MONTHLY", "amount": 990},
                    ],
                }],
            }]})
        assert request.url.path == f"/api/v1/subscriptions/{parent_id}"
        return httpx.Response(200, json={
            "id": str(parent_id), "status": "NEW", "periodicity": "MONTHLY",
            "subscriptionStatus": "CANCELLED" if canceled else None,
            "clientUtm": {"utm_content": parent_order},
        })

    class Login:
        async def authorize_access_token(self, _request):
            return {"userinfo": {"id": 123}}

    lava_client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(legacy.engine, lava_client, "merchant", uuid4(),
                       email_cipher=Fernet(Fernet.generate_key()),
                       monthly_enabled=True, monthly_admin_only=False)
    conf = CheckoutSettings("https://store.example.invalid", "x" * 48, "99", "synthetic")
    try:
        bind_monthly_offers(legacy.engine, lava.recurring, {plan_id: offer_id})
        customer = TestClient(checkout_app(lava, conf, Login()), base_url=conf.origin,
                              follow_redirects=False)
        assert customer.get("/auth/telegram/callback").status_code == 303
        catalog = customer.get("/")
        assert 'value="MONTHLY"' in catalog.text and "monthly_consent" in catalog.text
        intent, = re.findall(r'name="intent" value="([^"]+)"', catalog.text)
        data = {"intent": intent, "email": "buyer@example.invalid", "payment_method": "MONTHLY"}
        assert customer.post("/orders", data=data).status_code == 422
        assert customer.post("/orders", data=dict(
            data, monthly_consent="1", promo_code="PROMO",
        )).status_code == 422
        assert not post_count
        result = customer.post("/orders", data=dict(data, monthly_consent="1"))
        assert result.headers["location"] == "https://checkout.example.invalid"
        assert len(post_count) == 1
        status = customer.get(f"/orders/{parent_order}")
        url = f"/orders/{parent_order}/cancel-monthly"
        assert customer.post(url, data={"token": "forged"}).status_code == 403
        token, = re.findall(
            rf'action="{url}"><input type="hidden" name="token" value="([^"]+)"', status.text,
        )
        assert customer.post(url, data={"token": token}).status_code == 303
        assert deleted == [str(parent_id)] and len(post_count) == 1
        assert "Отключено" in customer.get(f"/orders/{parent_order}").text
    finally:
        lava_client.http.close()


def test_monthly_ambiguous_initial_invoice_recovers_without_second_post(setup, caplog):
    legacy, _, _, plan_id = setup
    offer_id, parent_id, order_id, other_id = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime.now(timezone.utc)
    posts = []

    def remote(request):
        if request.method == "POST":
            posts.append(request.method)
            raise httpx.ReadTimeout("Accepted but response lost")
        path = request.url.path
        if path == "/api/v2/products":
            return httpx.Response(200, json={"items": [{
                "type": "SUBSCRIPTION", "offers": [{
                    "id": str(offer_id), "prices": [
                        {"currency": "RUB", "periodicity": "MONTHLY", "amount": 990},
                    ],
                }],
            }]})
        if path == "/api/v2/invoices":
            assert request.url.params["invoiceTypes"] == "SUBSCRIPTION_FIRST_INVOICE"
            return httpx.Response(200, json={
                "page": 1, "size": 50, "total": 1,
                "items": [{
                    "id": str(parent_id), "type": "SUBSCRIPTION_FIRST_INVOICE",
                    "clientUtm": {"utm_content": str(order_id)},
                }],
            })
        assert path == f"/api/v2/invoices/{parent_id}"
        return httpx.Response(200, json={
            "id": str(parent_id), "type": "SUBSCRIPTION_FIRST_INVOICE",
            "status": "COMPLETED", "datetime": now.isoformat(),
            "clientUtm": {"utm_content": str(order_id)},
            "receipt": {"currency": "RUB", "amount": 990},
            "subscriptionDetails": {"expiredAt": (now + timedelta(days=31)).isoformat()},
        })

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(legacy.engine, client, "merchant", uuid4(),
                       email_cipher=Fernet(Fernet.generate_key()),
                       monthly_enabled=True, monthly_admin_only=False)
    try:
        bind_monthly_offers(legacy.engine, lava.recurring, {plan_id: offer_id})
        for oid in (order_id, other_id):
            lava.create_monthly_order(oid, 123, plan_id, 1, "https://shop.example.invalid",
                                      admin_access=False, admin_only_required=False)
        assert lava.start_invoice(order_id, "buyer@example.invalid")["status"] == "review"
        assert lava.start_invoice(order_id, "buyer@example.invalid")["status"] == "review"
        with pytest.raises(OrderConflict):
            lava.start_invoice(other_id, "buyer@example.invalid")
        expected = f"order_id={other_id} stage=monthly_claim reason=another_contract_open"
        assert expected in caplog.text
        assert "buyer@example.invalid" not in caplog.text
        assert posts == ["POST"]
        assert lava.reconcile(order_id, manual=True)["status"] == "paid"
        assert lava.order(order_id)["provider_id"] == parent_id
        assert lava.reconcile(order_id, manual=True)["status"] == "paid"
        with legacy.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
        assert posts == ["POST"]
    finally:
        client.http.close()
