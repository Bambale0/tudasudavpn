import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from tudasudavpn.bot import parse_rub
from tudasudavpn.bot_store import metadata, plans, users
from tudasudavpn.payment_api import create_app
from tudasudavpn.payments import (
    Billing,
    OrderConflict,
    PaymentError,
    YooKassa,
    orders,
    outbox,
    refund_observations,
)


class Gateway:
    def __init__(self):
        self.id = uuid4()
        self.status = "pending"
        self.order = None
        self.amount = "990.00"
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
            assert payload["amount"] == {"value": "990.00", "currency": "RUB"}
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
