import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from time import perf_counter
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import key_reissues, plans, subscriptions, users
from tudasudavpn.bot_store import metadata as bot_metadata
from tudasudavpn.control_store import ControlStore, nodes
from tudasudavpn.control_store import metadata as control_metadata
from tudasudavpn.customer_admin import CustomerAdmin
from tudasudavpn.fulfillment import Fulfillment, TestNode, assignments, cycle_heartbeat, metadata
from tudasudavpn.lava_billing import LavaBilling
from tudasudavpn.lava_monthly import contracts
from tudasudavpn.lava_recurring import bind_monthly_offers
from tudasudavpn.lava_top import LavaTop
from tudasudavpn.manual_grants import ManualGrants, grants
from tudasudavpn.payment_registry import BillingRegistry
from tudasudavpn.payments import (
    Billing,
    OrderConflict,
    Payment,
    PaymentError,
    YooKassa,
    orders,
    outbox,
)
from tudasudavpn.referrals import awards, referrals
from tudasudavpn.reissues import ReissueConflict, Reissues
from tudasudavpn.trials import TrialConflict, Trials, trial_rule, trials


class Stage:
    def __init__(self, engine):
        self.engine = engine
        self.control = ControlStore(engine, Fernet(Fernet.generate_key()))
        self.cipher = Fernet(Fernet.generate_key())
        self.reg = self.control.register(test_fulfillment=True)
        self.control.fetch(self.reg.node_id, self.reg.token)
        self.provider = Mock()
        self.payments = {}
        self.provider.get.side_effect = lambda provider_id: self.payments[provider_id]
        self.billing = Billing(engine, self.provider)
        self.worker = Fulfillment(
            self.billing, self.control, self.cipher,
            TestNode(self.reg.node_id, "vless://{uuid}@vpn.example.invalid:443"),
        )
        with engine.begin() as db:
            db.execute(users.insert(), [{"id": 123}, {"id": 456}])
            self.plan_id = db.execute(plans.insert().values(
                name="Example", duration_days=30, price_stars=100,
                price_kopecks=100000, published=True,
            ).returning(plans.c.id)).scalar_one()

    def pay(self, user_id=123):
        order_id, provider_id = uuid4(), uuid4()
        self.billing.create_order(
            order_id, user_id, self.plan_id, 1, "https://shop.example.invalid",
        )
        payment = Payment(provider_id, order_id, 100000, "succeeded", True, True, 0, None)
        self.payments[provider_id] = payment
        self.billing.apply(payment)
        return order_id

    def job(self, order_id):
        with self.engine.connect() as db:
            return db.execute(sa.select(outbox).where(
                outbox.c.order_id == order_id,
            )).mappings().one()

    def refund(self, order_id, amount=100000):
        provider_id = self.billing.order(order_id)["provider_id"]
        payment = replace(self.payments[provider_id], refunded=amount)
        self.payments[provider_id] = payment
        self.billing.apply(payment)

    def subscription(self, user_id=123):
        with self.engine.connect() as db:
            return db.execute(sa.select(subscriptions).where(
                subscriptions.c.user_id == user_id,
            )).mappings().one_or_none()

    def ack(self):
        snapshot = self.control.fetch(self.reg.node_id, self.reg.token)
        self.control.acknowledge(self.reg.node_id, self.reg.token, snapshot.revision)
        return snapshot


@pytest.fixture
def stage():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")
    engine = sa.create_engine(url, hide_parameters=True)
    schema = f"fulfill_test_{uuid4().hex}"
    isolated = engine.execution_options(schema_translate_map={None: schema})
    try:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema(schema))
        control_metadata.create_all(isolated)
        bot_metadata.create_all(isolated)
        metadata.create_all(isolated)
        yield Stage(isolated)
    finally:
        with engine.begin() as db:
            db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def test_live_fulfillment_cannot_consume_test_orders_or_test_nodes(stage):
    test_order = stage.pay()
    provider = YooKassa("live-shop", "live_synthetic", test_mode=False)
    provider.get = Mock()
    live = Billing(stage.engine, provider)
    live_order, provider_id = uuid4(), uuid4()
    live.create_order(live_order, 456, stage.plan_id, 1, "https://shop.example.invalid")
    payment = Payment(provider_id, live_order, 100000, "succeeded", True, False, 0, None)
    provider.get.return_value = payment
    live.apply(payment)
    test_node = TestNode(stage.reg.node_id, "vless://{uuid}@vpn.example.invalid:443")
    try:
        with pytest.raises(ValueError, match="modes must agree"):
            Fulfillment(live, stage.control, stage.cipher, test_node)
        wrong = Fulfillment(live, stage.control, stage.cipher, test_node, test_mode=False)
        assert wrong.process(test_order) == "waiting_payment"
        assert wrong.process(live_order) == "waiting_test_node"
        assert stage.subscription(456) is None
        reg = stage.control.register(test_fulfillment=False)
        stage.control.fetch(reg.node_id, reg.token)
        worker = Fulfillment(
            live, stage.control, stage.cipher,
            TestNode(reg.node_id, "vless://{uuid}@vpn.example.invalid:443"),
            test_mode=False,
        )
        assert worker.process(live_order) == "waiting_ack"
        snapshot = stage.control.fetch(reg.node_id, reg.token)
        stage.control.acknowledge(reg.node_id, reg.token, snapshot.revision)
        assert worker.process(live_order) == "complete"
        assert stage.subscription(456) is not None
        assert stage.subscription(123) is None
        assert stage.worker.process(live_order) == "waiting_payment"
    finally:
        provider.http.close()


def test_paid_order_ack_gate_and_duplicate_workers(stage):
    order = stage.pay()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stage.worker.process(order), range(2)))
    assert results == ["waiting_ack", "waiting_ack"]
    assert stage.subscription() is None
    target = stage.job(order)
    assert target["node_revision"] == 1
    assert target["processed_at"] is None
    assert stage.worker.process(order) == "waiting_ack"
    snapshot = stage.ack()
    assert len(snapshot.credentials) == 1
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stage.worker.process(order), range(2)))
    assert results == ["complete", "complete"]
    sub = stage.subscription()
    assert sub["expires_at"] == target["target_expires_at"]
    config = stage.cipher.decrypt(bytes(sub["encrypted_config"]))
    assert str(snapshot.credentials[0].secret).encode() in config
    assert stage.job(order)["processed_at"] is not None


def test_concurrent_renewals_keep_same_key_and_each_add_once(stage):
    first, second = stage.pay(), stage.pay()
    assert stage.worker.process(first) == "waiting_ack"
    assert stage.worker.process(second) == "waiting_previous_order"
    original = stage.ack().credentials[0]
    assert stage.worker.process(first) == "complete"
    initial = stage.subscription()
    assert stage.worker.process(second) == "waiting_ack"
    assert stage.subscription()["expires_at"] == initial["expires_at"]
    renewed = stage.ack().credentials[0]
    assert renewed.key_id == original.key_id and renewed.secret == original.secret
    assert renewed.expires_at == original.expires_at + 30 * 86400
    assert stage.worker.process(second) == "complete"
    assert stage.worker.process(second) == "complete"
    assert stage.subscription()["expires_at"].timestamp() == renewed.expires_at
    assert stage.subscription()["encrypted_config"] == initial["encrypted_config"]


def test_no_issue_for_unapproved_node(stage):
    order = stage.pay()
    with stage.engine.begin() as db:
        db.execute(nodes.update().where(nodes.c.id == stage.reg.node_id).values(
            test_fulfillment=False,
        ))
    assert stage.worker.process(order) == "waiting_test_node"
    assert stage.subscription() is None
    assert stage.job(order)["node_revision"] is None
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(assignments)) == 0


def test_refunded_before_grant_is_canceled_without_publishing_access(stage):
    order = stage.pay()
    provider_id = stage.billing.order(order)["provider_id"]
    stage.payments[provider_id] = replace(stage.payments[provider_id], refunded=100000)
    assert stage.worker.process(order) == "refund_reconciled"
    assert stage.job(order)["refund_reconciled_at"] is not None
    assert stage.subscription() is None
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) is None


@pytest.mark.parametrize("finalized", [False, True])
def test_refund_first_order_removes_only_its_key_and_allows_repurchase(stage, finalized):
    order, other = stage.pay(), stage.pay(456)
    assert stage.worker.process(order) == "waiting_ack"
    if finalized:
        stage.ack()
        assert stage.worker.process(order) == "complete"
    assert stage.worker.process(other) == "waiting_ack"
    previous = stage.ack()
    stage.refund(order)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stage.worker.process_refund(order), range(2)))
    assert results == ["refund_reconciled", "refund_reconciled"]
    snapshot = stage.ack()
    assert snapshot.revision == previous.revision + 1
    assert len(snapshot.credentials) == 1
    assert stage.subscription() is None
    assert stage.job(order)["refund_node_revision"] == snapshot.revision
    assert stage.worker.process(other) == "complete"
    assert stage.worker.process(stage.pay()) == "waiting_ack"


def test_full_renewal_refund_restores_earlier_access_after_partial_review(stage):
    original, renewal = stage.pay(), stage.pay()
    assert stage.worker.process(original) == "waiting_ack"
    before = stage.ack().credentials[0]
    assert stage.worker.process(original) == "complete"
    original_subscription = stage.subscription()
    assert stage.worker.process(renewal) == "waiting_ack"
    stage.ack()
    assert stage.worker.process(renewal) == "complete"
    stage.refund(renewal, 1000)
    assert stage.worker.process_refund(renewal) == "review"
    assert stage.job(renewal)["review_reason"] == "partial_refund"
    stage.refund(renewal)
    assert stage.worker.run_due() == 1
    assert stage.ack().credentials == (before,)
    assert stage.subscription() == original_subscription


def test_refund_older_order_preserves_newer_access_for_review(stage):
    order, later = stage.pay(), stage.pay()
    for paid in (order, later):
        assert stage.worker.process(paid) == "waiting_ack"
        snapshot = stage.ack()
        assert stage.worker.process(paid) == "complete"
    stage.refund(order)
    assert stage.worker.process_refund(order) == "review"
    assert stage.job(order)["review_reason"] == "refund_access_requires_review"
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) == snapshot


def test_newer_snapshot_without_ack_does_not_activate(stage):
    first, second = stage.pay(), stage.pay(456)
    assert stage.worker.process(first) == "waiting_ack"
    stage.ack()
    assert stage.worker.process(second) == "waiting_ack"
    assert stage.worker.process(first) == "waiting_ack"
    assert stage.subscription() is None
    stage.ack()
    assert stage.worker.process(first) == "complete"
    assert stage.worker.process(second) == "complete"


def test_unpaid_order_never_creates_assignment(stage):
    order = uuid4()
    stage.billing.create_order(order, 123, stage.plan_id, 1, "https://shop.example.invalid")
    assert stage.worker.process(order) == "waiting_payment"
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) is None
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(orders.c.status).where(orders.c.id == order)) == "creating"


def manual_request(stage, *, user=123, confirmed=True, days=15):
    grant_id = uuid4()
    with stage.engine.begin() as db:
        revision = db.scalar(sa.select(users.c.access_revision).where(users.c.id == user))
        db.execute(grants.insert().values(
            id=grant_id, request_key=grant_id.hex, actor_id=999, user_id=user,
            access_revision=revision, plan_id=stage.plan_id, plan_revision=1,
            plan_name="Example", duration_days=days,
            confirmed_at=sa.func.now() if confirmed else None,
        ))
    return grant_id


def test_manual_only_worker_leaves_paid_order_queued_without_provider(stage):
    order_id = stage.pay()
    grant_id = manual_request(stage)
    worker = Fulfillment(None, stage.control, stage.cipher, stage.worker.pool)
    assert worker.run_due() == 1
    snapshot = stage.ack()
    assert len(snapshot.credentials) == 1
    assert worker.process_manual(grant_id) == "complete"
    assert worker.process(order_id) == "payments_disabled"
    assert stage.job(order_id)["node_revision"] is None
    stage.provider.get.assert_not_called()


def test_fulfillment_heartbeat_is_replaced_after_a_cycle(tmp_path):
    status = tmp_path / "cycle"
    cycle_heartbeat(None)
    cycle_heartbeat(status)
    assert status.read_bytes() == b"ok\n"
    assert list(tmp_path.iterdir()) == [status]


def test_trial_cannot_repeat_and_waits_for_real_node_ack(stage):
    with stage.engine.begin() as db:
        db.execute(trial_rule.insert().values(id=1))
    stage.pay(456)

    async def eligibility():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        isolated = engine.execution_options(
            schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
        )
        service = Trials(isolated)
        try:
            with pytest.raises(TrialConflict):
                await service.request(123)
            await service.configure(999, 1, True, stage.plan_id, 3)
            with pytest.raises(TrialConflict):
                await service.configure(999, 1, False, None, None)
            with pytest.raises(TrialConflict):
                await service.request(456)
            results = await asyncio.gather(*(service.request(123) for _ in range(4)))
            assert results == ["pending"] * 4
        finally:
            await engine.dispose()

    asyncio.run(eligibility())
    worker = Fulfillment(None, stage.control, stage.cipher, stage.worker.pool)
    assert worker.run_due() == 1
    assert worker.process_trial(123) == "waiting_ack"
    assert stage.subscription() is None
    snapshot = stage.ack()
    assert len(snapshot.credentials) == 1
    assert worker.process_trial(123) == "complete"
    assert snapshot.credentials[0].expires_at == stage.subscription()["expires_at"].timestamp()
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(trials)) == 1

    async def no_second_trial():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        try:
            isolated = engine.execution_options(
                schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
            )
            assert await Trials(isolated).request(123) == "used"
        finally:
            await engine.dispose()

    asyncio.run(no_second_trial())
    stage.provider.get.assert_not_called()


def test_key_reissue_preserves_expiry_and_only_releases_replacement_after_ack(stage):
    order_id = stage.pay()
    assert stage.worker.process(order_id) == "waiting_ack"
    original = stage.ack().credentials[0]
    assert stage.worker.process(order_id) == "complete"
    initial = stage.subscription()

    async def prepare():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        try:
            isolated = engine.execution_options(
                schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
            )
            service = Reissues(isolated, stage.control.cipher, stage.cipher)
            changing, revision = await service.status(123)
            assert changing is False and revision is not None
            with pytest.raises(ReissueConflict):
                await service.prepare(456, revision)
            await service.prepare(123, revision)
            with pytest.raises(ReissueConflict):
                await service.prepare(123, revision)
            assert await service.status(123) == (True, None)
        finally:
            await engine.dispose()

    asyncio.run(prepare())
    with stage.engine.connect() as db:
        job_id = db.scalar(sa.select(key_reissues.c.id))
    assert stage.subscription()["encrypted_config"] is None
    assert stage.worker.process_reissue(job_id) == "waiting_ack"
    new, = stage.ack().credentials
    assert new.secret != original.secret and new.key_id != original.key_id
    assert new.expires_at == original.expires_at
    assert stage.worker.process_reissue(job_id) == "complete"
    updated = stage.subscription()
    assert updated["expires_at"] == initial["expires_at"]
    assert str(new.secret).encode() in stage.cipher.decrypt(bytes(updated["encrypted_config"]))


def test_manual_grant_and_extension_share_ack_without_payments(stage):
    grant = manual_request(stage)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: stage.worker.process_manual(grant), range(2)))
    assert results == ["waiting_ack", "waiting_ack"]
    assert stage.subscription() is None
    original = stage.ack().credentials[0]
    assert stage.worker.process_manual(grant) == "complete"
    assert stage.worker.process_manual(grant) == "complete"
    extension = manual_request(stage, days=7)
    assert stage.worker.process_manual(extension) == "waiting_ack"
    renewed = stage.ack().credentials[0]
    assert renewed.secret == original.secret
    assert renewed.expires_at == original.expires_at + 7 * 86400
    assert stage.worker.process_manual(extension) == "complete"
    assert stage.subscription()["expires_at"].timestamp() == renewed.expires_at
    stage.provider.get.assert_not_called()
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(orders)) == 0


def test_paid_order_waits_for_prepared_manual_grant(stage):
    grant = manual_request(stage)
    assert stage.worker.process_manual(grant) == "waiting_ack"
    order = stage.pay()
    assert stage.worker.process(order) == "waiting_previous_order"
    stage.ack()
    assert stage.worker.process_manual(grant) == "complete"
    assert stage.worker.process(order) == "waiting_ack"
    stage.ack()
    assert stage.worker.process(order) == "complete"


def test_unconfirmed_and_blocked_manual_grants_never_provision(stage):
    draft = manual_request(stage, confirmed=False)
    assert stage.worker.process_manual(draft) == "waiting_confirmation"
    confirmed = manual_request(stage)
    with stage.engine.begin() as db:
        db.execute(users.update().where(users.c.id == 123).values(
            blocked=True, access_revision=2,
        ))
    assert stage.worker.process_manual(confirmed) == "review"
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) is None


def test_capacity_is_serialized_across_concurrent_orders(stage):
    with stage.engine.begin() as db:
        db.execute(nodes.update().where(nodes.c.id == stage.reg.node_id).values(capacity=1))
    first, second = stage.pay(), stage.pay(456)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(stage.worker.process, (first, second)))
    assert sorted(results) == ["waiting_ack", "waiting_node_admission"]
    snapshot = stage.ack()
    assert len(snapshot.credentials) == 1
    winner = first if results[0] == "waiting_ack" else second
    assert stage.worker.process(winner) == "complete"


def test_maintenance_redirects_new_assignment_and_preserves_renewal(stage):
    first = stage.pay()
    assert stage.worker.process(first) == "waiting_ack"
    original = stage.ack().credentials[0]
    assert stage.worker.process(first) == "complete"
    spare = stage.control.register(test_fulfillment=True)
    stage.control.fetch(spare.node_id, spare.token)
    worker = Fulfillment(stage.billing, stage.control, stage.cipher, (
        TestNode(stage.reg.node_id, "vless://{uuid}@first.example.invalid:443"),
        TestNode(spare.node_id, "vless://{uuid}@second.example.invalid:443"),
    ))
    with stage.engine.begin() as db:
        db.execute(nodes.update().where(nodes.c.id == stage.reg.node_id).values(
            maintenance=True, capacity=1,
        ))
    second = stage.pay(456)
    assert worker.process(second) == "waiting_ack"
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(assignments.c.node_id).where(
            assignments.c.user_id == 456,
        )) == spare.node_id
    renewal = stage.pay()
    assert worker.process(renewal) == "waiting_ack"
    updated = stage.ack().credentials[0]
    assert updated.secret == original.secret
    assert updated.expires_at == original.expires_at + 30 * 86400
    assert worker.process(renewal) == "complete"


@pytest.mark.parametrize("refunded", [False, True])
def test_referral_bonus_requires_payment_and_node_ack(stage, refunded):
    order = stage.pay(456)
    assert stage.worker.process(order) == "waiting_ack"
    stage.ack()
    assert stage.worker.process(order) == "complete"
    grant_id = manual_request(stage, days=7)
    with stage.engine.begin() as db:
        db.execute(referrals.insert().values(
            invitee_id=456, inviter_id=123, plan_id=stage.plan_id,
            bonus_days=7, hold_days=0,
        ))
        db.execute(awards.insert().values(
            invitee_id=456, order_id=order, grant_id=grant_id, actor_id=999,
        ))
    worker = Fulfillment(None, stage.control, stage.cipher, stage.worker.pool)
    assert worker.process_manual(grant_id) == "payments_disabled"
    assert stage.subscription() is None
    if refunded:
        stage.refund(order)
        assert stage.worker.process_manual(grant_id) == "review"
        assert stage.subscription() is None
    else:
        assert stage.worker.process_manual(grant_id) == "waiting_ack"
        assert stage.subscription() is None
        stage.ack()
        assert stage.worker.process_manual(grant_id) == "complete"
        assert stage.subscription() is not None
        assert stage.worker.process_manual(grant_id) == "complete"


@pytest.mark.parametrize("action", ["revoke", "block"])
@pytest.mark.parametrize("paid_before_change", [False, True])
def test_revocation_fences_previous_order_even_after_unblock(stage, action, paid_before_change):
    if paid_before_change:
        order_id = stage.pay()
    else:
        order_id = uuid4()
        stage.billing.create_order(
            order_id, 123, stage.plan_id, 1, "https://shop.example.invalid",
        )

    async def change():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        try:
            isolated = engine.execution_options(
                schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
            )
            admin = CustomerAdmin(isolated, stage.control.cipher)
            revision = await admin.change(999, 123, 1, action)
            if action == "block":
                await admin.change(999, 123, revision, "unblock")
        finally:
            await engine.dispose()

    asyncio.run(change())
    if not paid_before_change:
        provider_id = uuid4()
        payment = Payment(provider_id, order_id, 100000, "succeeded", True, True, 0, None)
        stage.payments[provider_id] = payment
        stage.billing.apply(payment)

    assert stage.billing.order(order_id)["status"] == "paid"
    assert stage.worker.process(order_id) == "review"
    assert stage.job(order_id)["review_reason"] == "customer_access_epoch_changed"
    assert stage.job(order_id)["node_revision"] is None
    assert stage.subscription() is None
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) is None
    # A new explicitly authorized purchase can proceed; prior money is retained
    # for refund/review rather than silently re-used to restore access.
    fresh = stage.pay()
    assert stage.billing.order(fresh)["access_epoch"] == 2
    assert stage.worker.process(fresh) == "waiting_ack"
    stage.ack()
    assert stage.worker.process(fresh) == "complete"
    stage.refund(order_id)
    assert stage.worker.process_refund(order_id) == "refund_reconciled"
    assert stage.subscription() is not None


def test_prepared_order_cannot_finalize_after_admin_revoke(stage):
    order = stage.pay()
    assert stage.worker.process(order) == "waiting_ack"
    snapshot = stage.ack()
    assert len(snapshot.credentials) == 1

    async def change():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        try:
            isolated = engine.execution_options(
                schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
            )
            admin = CustomerAdmin(isolated, stage.control.cipher)
            await admin.change(999, 123, 2, "revoke")
        finally:
            await engine.dispose()

    asyncio.run(change())
    assert stage.ack().credentials == ()
    assert stage.worker.process(order) == "review"
    assert stage.job(order)["review_reason"] == "customer_access_epoch_changed"
    assert stage.subscription() is None


@pytest.mark.parametrize("old_state", ["completed_manual", "prepared_manual", "prepared_paid"])
def test_explicit_new_grant_waits_for_revocation_ack_and_gets_new_key(stage, old_state):
    paid = old_state == "prepared_paid"
    old = stage.pay() if paid else manual_request(stage)
    process = stage.worker.process if paid else stage.worker.process_manual
    assert process(old) == "waiting_ack"
    old_key, = stage.ack().credentials
    if old_state == "completed_manual":
        assert process(old) == "complete"

    async def revoke_and_grant():
        engine = create_async_engine(stage.engine.url, hide_parameters=True)
        try:
            isolated = engine.execution_options(
                schema_translate_map=stage.engine.get_execution_options()["schema_translate_map"],
            )
            admin = CustomerAdmin(isolated, stage.control.cipher)
            card = await admin.card(123)
            revision = await admin.change(999, 123, card.customer.access_revision, "block")
            revision = await admin.change(999, 123, revision, "unblock")
            assert (await admin.card(123)).pending_revocation
            service = ManualGrants(isolated)
            request = await service.draft(999, 773, 123, revision, stage.plan_id, 7)
            await service.confirm(999, request["id"])
            return request["id"]
        finally:
            await engine.dispose()

    fresh = asyncio.run(revoke_and_grant())
    assert stage.worker.process_manual(fresh) == "waiting_revocation_ack"
    assert stage.ack().credentials == ()
    assert stage.worker.process_manual(fresh) == "waiting_ack"
    sub = stage.subscription()
    assert sub is None or sub["revoked_at"] is not None
    new_key, = stage.ack().credentials
    assert new_key.key_id != old_key.key_id and new_key.secret != old_key.secret
    assert stage.worker.process_manual(fresh) == "complete"
    sub = stage.subscription()
    assert sub["revoked_at"] is None
    assert sub["expires_at"].timestamp() == new_key.expires_at
    if old_state != "completed_manual":
        assert process(old) == "review"
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(assignments)) == 1
        assert db.scalar(sa.select(sa.func.count()).select_from(orders)) == int(paid)


def test_concurrent_release_capacity(stage):
    """Bounded synthetic contention test, not a throughput claim about live Xray."""
    user_ids = list(range(1000, 1064))
    capacity = 32
    with stage.engine.begin() as db:
        db.execute(users.insert(), [{"id": user_id} for user_id in user_ids])
        db.execute(nodes.update().where(nodes.c.id == stage.reg.node_id).values(
            capacity=capacity,
        ))
    order_ids = [stage.pay(user_id) for user_id in user_ids]
    start = perf_counter()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(stage.worker.process, order_ids))
    prepare_seconds = perf_counter() - start
    admitted = [order for order, result in zip(order_ids, results, strict=True)
                if result == "waiting_ack"]
    assert len(admitted) == capacity
    assert results.count("waiting_node_admission") == len(order_ids) - capacity
    snapshot = stage.ack()
    assert len(snapshot.credentials) == capacity
    assert len({key.secret for key in snapshot.credentials}) == capacity
    start = perf_counter()
    # Double delivery simulates replays after a lost response.
    with ThreadPoolExecutor(max_workers=8) as pool:
        complete = list(pool.map(stage.worker.process, admitted * 2))
    ack_seconds = perf_counter() - start
    assert complete == ["complete"] * (capacity * 2)
    with stage.engine.connect() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(assignments)) == capacity
        assert db.scalar(sa.select(sa.func.count()).select_from(subscriptions)) == capacity
        assert db.scalar(sa.select(sa.func.count()).select_from(outbox).where(
            outbox.c.processed_at.is_not(None),
        )) == capacity
    assert stage.control.fetch(stage.reg.node_id, stage.reg.token) == snapshot
    print(
        f"Release contention: {len(order_ids)} requests, 8 workers, capacity {capacity}; "
        f"prepare {prepare_seconds:.3f}s, {len(complete)} finalize/replay calls "
        f"{ack_seconds:.3f}s; no over-allocation"
    )


def test_lava_and_yookassa_share_live_ack_pipeline(stage):
    reg = stage.control.register(test_fulfillment=False)
    stage.control.fetch(reg.node_id, reg.token)
    order_id, invoice_id = uuid4(), uuid4()
    client = LavaTop("synthetic", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={
            "id": str(invoice_id), "type": "INVOICE", "status": "COMPLETED",
            "clientUtm": {"utm_content": str(order_id)},
            "receipt": {"amount": 1000, "currency": "RUB"},
            "paymentUrl": "https://checkout.example.invalid",
        } if request.method == "GET" else {
            "id": str(invoice_id), "status": "new",
            "paymentUrl": "https://checkout.example.invalid",
        }),
    ))
    lava = LavaBilling(stage.engine, client, "merchant", uuid4())
    yoo_client = YooKassa("live-shop", "live_synthetic", test_mode=False)
    yoo = Billing(stage.engine, yoo_client)
    registry = BillingRegistry((yoo, lava))
    try:
        lava.create_order(order_id, 456, stage.plan_id, 1, "https://shop.example.invalid")
        lava.start_invoice(order_id, "buyer@example.invalid")
        with stage.engine.begin() as db:
            db.execute(orders.update().where(orders.c.id == order_id).values(
                next_check=sa.func.now(),
            ))
        assert lava.run_due() == 1
        assert registry.order(order_id)["status"] == "paid"
        assert yoo.order(order_id) is None
        worker = Fulfillment(
            registry, stage.control, stage.cipher,
            TestNode(reg.node_id, "vless://{uuid}@vpn.example.invalid:443"),
            test_mode=False,
        )
        assert worker.process(order_id) == "waiting_ack"
        assert stage.subscription(456) is None
        snapshot = stage.control.fetch(reg.node_id, reg.token)
        stage.control.acknowledge(reg.node_id, reg.token, snapshot.revision)
        assert worker.process(order_id) == "complete"
        assert stage.subscription(456)["expires_at"] == stage.job(order_id)["target_expires_at"]
        assert worker.process(order_id) == "complete"
        assert len(snapshot.credentials) == 1
    finally:
        client.http.close()
        yoo_client.http.close()

def test_monthly_subscription_renewal_and_cancellation_share_live_ack_pipeline(stage):
    offer_id, parent_id, child_id = uuid4(), uuid4(), uuid4()
    initial_id, duplicate_id = uuid4(), uuid4()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    first_end = now + timedelta(days=31)
    next_end = first_end + timedelta(days=28)
    receipt = {"currency": "RUB", "amount": 1000}
    first = {
        "id": str(parent_id), "type": "SUBSCRIPTION_FIRST_INVOICE", "status": "NEW",
        "datetime": now.isoformat(), "clientUtm": {"utm_content": str(initial_id)},
        "receipt": receipt, "subscriptionDetails": {"expiredAt": first_end.isoformat()},
    }
    child = {
        "id": str(child_id), "type": "SUBSCRIPTION_RENEWAL", "status": "COMPLETED",
        "datetime": first_end.isoformat(), "parentInvoice": {"id": str(parent_id)},
        "receipt": {"currency": "RUB", "amount": 999},
        "subscriptionDetails": {"expiredAt": next_end.isoformat()},
    }
    snapshot = {
        "id": str(parent_id), "periodicity": "MONTHLY", "status": "COMPLETED",
        "subscriptionStatus": "ACTIVE", "expiredAt": first_end.isoformat(),
        "receipt": receipt, "clientUtm": {"utm_content": str(initial_id)},
        "recurrentPayments": [],
    }
    posts, deletes = [], []

    def remote(request):
        path = request.url.path
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["periodicity"] == "MONTHLY" and "amount" not in body
            assert body["paymentMethod"] == "CARD"
            assert body["offerId"] == str(offer_id)
            posts.append(body["clientUtm"]["utm_content"])
            return httpx.Response(201, json={
                "id": str(parent_id), "status": "new",
                "paymentUrl": "https://checkout.example.invalid",
            })
        if request.method == "DELETE":
            assert request.url.params["contractId"] == str(parent_id)
            assert request.url.params["email"] == "original@example.invalid"
            deletes.append(path)
            snapshot["subscriptionStatus"] = "CANCELLED"
            raise httpx.ReadTimeout("Cancellation accepted; response lost")
        if path == "/api/v2/products":
            return httpx.Response(200, json={"items": [{
                "type": "SUBSCRIPTION", "offers": [{
                    "id": str(offer_id), "prices": [
                        {"currency": "RUB", "periodicity": "MONTHLY", "amount": 1000},
                    ],
                }],
            }]})
        if path == f"/api/v2/invoices/{parent_id}":
            return httpx.Response(200, json=first)
        if path == f"/api/v2/invoices/{child_id}":
            return httpx.Response(200, json=child)
        assert path == f"/api/v1/subscriptions/{parent_id}"
        return httpx.Response(200, json=snapshot)

    client = LavaTop("synthetic", transport=httpx.MockTransport(remote))
    lava = LavaBilling(stage.engine, client, "merchant", uuid4(),
                       email_cipher=Fernet(Fernet.generate_key()),
                       monthly_enabled=True, monthly_admin_only=False)
    try:
        bind_monthly_offers(stage.engine, lava.recurring, {stage.plan_id: offer_id})
        for order_id in (initial_id, duplicate_id):
            lava.create_monthly_order(order_id, 456, stage.plan_id, 1,
                                      "https://shop.example.invalid",
                                      admin_access=False, admin_only_required=False)
        assert lava.start_invoice(initial_id, "original@example.invalid")["status"] == "pending"
        repeated = lava.start_invoice(initial_id, "original@example.invalid")
        assert repeated["provider_id"] == parent_id
        with pytest.raises(OrderConflict):
            lava.start_invoice(duplicate_id, "duplicate@example.invalid")
        assert posts == [str(initial_id)]
        assert lava.order(initial_id)["status"] == "pending"
        assert stage.subscription(456) is None
        first["status"] = "COMPLETED"
        assert lava.reconcile(initial_id, manual=True)["status"] == "paid"
        assert lava.order(initial_id)["lava_paid_seconds"] == 31 * 86400
        assert lava.run_monthly_due(20) == 1
        assert lava.monthly_status(456)["last_status"] == "ACTIVE"

        reg = stage.control.register(test_fulfillment=False)
        stage.control.fetch(reg.node_id, reg.token)
        worker = Fulfillment(
            BillingRegistry((lava,)), stage.control, stage.cipher,
            TestNode(reg.node_id, "vless://{uuid}@vpn.example.invalid:443"), test_mode=False,
        )

        def complete(order_id):
            assert worker.process(order_id) == "waiting_ack"
            config = stage.control.fetch(reg.node_id, reg.token)
            stage.control.acknowledge(reg.node_id, reg.token, config.revision)
            assert worker.process(order_id) == "complete"

        complete(initial_id)
        prior_expiry = stage.subscription(456)["expires_at"]
        snapshot["recurrentPayments"] = [
            {"id": str(child_id), "status": "COMPLETED", "datetime": first_end.isoformat()},
        ]
        snapshot["expiredAt"] = next_end.isoformat()
        with pytest.raises(PaymentError):
            lava.sync_monthly(initial_id)
        with stage.engine.connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 1
        child["receipt"]["amount"] = 1000
        # Simultaneous provider observations and duplicate receipts are idempotent.
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: lava.sync_monthly(initial_id), range(2)))
        with stage.engine.connect() as db:
            renewal_id = db.scalar(sa.select(orders.c.id).where(orders.c.provider_id == child_id))
            assert db.scalar(sa.select(sa.func.count()).select_from(outbox)) == 2
            assert db.scalar(sa.select(orders.c.lava_paid_seconds).where(
                orders.c.id == renewal_id,
            )) == 28 * 86400
            assert db.scalar(sa.select(sa.func.count()).select_from(contracts)) == 1
        complete(renewal_id)
        assert stage.subscription(456)["expires_at"] == prior_expiry + timedelta(days=28)
        with pytest.raises(OrderConflict):
            lava.cancel_monthly(initial_id, 123)
        original_expiry = stage.subscription(456)["expires_at"]
        with stage.engine.begin() as db:
            lava._save_email(db, 456, "new@example.invalid")
        # New sales can be closed while cancellation and renewals keep working.
        lava.monthly_enabled = False
        result = lava.cancel_monthly(initial_id, 456)
        assert result["cancel_requested_at"] is not None and result["closed_at"] is None
        lava.sync_monthly(initial_id)
        assert lava.monthly_status(456)["closed_at"] is not None
        lava.cancel_monthly(initial_id, 456)
        assert len(deletes) == 1 and posts == [str(initial_id)]
        assert stage.subscription(456)["expires_at"] == original_expiry
    finally:
        client.http.close()
