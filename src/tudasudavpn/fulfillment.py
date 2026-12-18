"""Durable two-phase fulfillment for an explicitly authorized node pool."""

import argparse
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.dialects.postgresql import insert

from tudasudavpn.access_policy import pending_revocation, revoked_after
from tudasudavpn.bot_store import key_reissues, pending_key_reissue, subscriptions, users
from tudasudavpn.control_store import ControlStore, nodes
from tudasudavpn.manual_grants import grants, prepared_grant
from tudasudavpn.payment_registry import BillingRegistry, billing_registry_from_env
from tudasudavpn.payments import Billing, orders, outbox, payment_test_mode
from tudasudavpn.referrals import awards, qualified_order
from tudasudavpn.trials import has_access_history, trials
from tudasudavpn.vpn import Credential

log = logging.getLogger(__name__)
metadata = sa.MetaData()
assignments = sa.Table(
    "vpn_assignments", metadata,
    sa.Column("user_id", sa.ForeignKey(users.c.id), primary_key=True, autoincrement=False),
    sa.Column("node_id", sa.ForeignKey(nodes.c.id), nullable=False),
    sa.Column("key_id", sa.Uuid(), nullable=False, unique=True),
    sa.Column("encrypted_config", sa.LargeBinary(), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
              server_default=sa.func.now()),
)
sa.Index("ix_vpn_assignments_node_id", assignments.c.node_id)


def prepared_trial(user_id: int):
    return sa.exists(sa.select(1).where(
        trials.c.user_id == user_id, trials.c.node_revision.is_not(None),
        trials.c.processed_at.is_(None),
        ~revoked_after(user_id, trials.c.access_revision + 1),
    ))


def prepared_paid_order(user_id: int, *, exclude=None):
    query = sa.select(1).select_from(orders.join(outbox)).where(
        orders.c.user_id == user_id, outbox.c.node_revision.is_not(None),
        outbox.c.processed_at.is_(None), outbox.c.refund_reconciled_at.is_(None),
        ~revoked_after(user_id, outbox.c.target_access_revision),
    )
    if exclude is not None:
        query = query.where(outbox.c.order_id != exclude)
    return sa.exists(query)


@dataclass(frozen=True)
class TestNode:
    __test__ = False
    node_id: UUID
    template: str = field(repr=False)
    freshness_seconds: int = 120

    def __post_init__(self):
        if not 1 <= self.freshness_seconds <= 3600:
            raise ValueError("Invalid node freshness threshold")
        self.config(uuid4())

    def config(self, secret: UUID) -> bytes:
        if not self.template.startswith("vless://{uuid}@") or self.template.count("{uuid}") != 1:
            raise ValueError("Invalid test configuration template")
        text = self.template.replace("{uuid}", str(secret))
        if (not 8 < len(text) <= 1024 or any(not 33 <= ord(c) <= 126 for c in text)
                or "{" in text or "}" in text):
            raise ValueError("Invalid test configuration template")
        parsed = urlsplit(text)
        if (parsed.scheme != "vless" or parsed.username != str(secret) or parsed.password
                or not parsed.hostname or not parsed.port):
            raise ValueError("Invalid test configuration endpoint")
        return text.encode("ascii")


class Fulfillment:
    def __init__(
        self, billing: Billing | BillingRegistry | None, control: ControlStore, cipher: Fernet,
        node: TestNode | tuple[TestNode, ...], *, test_mode: bool = True,
    ):
        if billing is not None and billing.engine is not control.engine:
            raise ValueError("Fulfillment requires one transactional database")
        if billing is not None and billing.test_mode is not test_mode:
            raise ValueError("Payment and node pool modes must agree")
        self.test_mode = test_mode
        self.billing = billing
        self.engine = control.engine
        self.control = control
        self.cipher = cipher
        configured = (node,) if isinstance(node, TestNode) else node
        if (not 1 <= len(configured) <= 32
                or len({n.node_id for n in configured}) != len(configured)):
            raise ValueError("Invalid test node pool")
        self.pool = tuple(sorted(configured, key=lambda n: n.node_id))

    def _available(self, candidate, row, now):
        return (
            row["test_fulfillment"] is self.test_mode and row["token_digest"] is not None
            and row["last_seen"] is not None
            and row["last_seen"] >= now - timedelta(seconds=candidate.freshness_seconds)
        )

    @staticmethod
    def _admits(row, keys, now):
        active = sum(key.expires_at > now.timestamp() for key in keys)
        return not row["maintenance"] and (row["capacity"] is None or active < row["capacity"])

    def _select_node(self, db, assignment):
        choices = self.pool
        if assignment is not None:
            choices = tuple(n for n in choices if n.node_id == assignment["node_id"])
            if not choices:
                return None, "node_assignment_changed"
        eligible = []
        available = False
        # Acquire candidate row locks in a stable order; node setting edits use the same lock.
        for candidate in choices:
            try:
                row, keys = self.control.locked_snapshot(db, candidate.node_id)
            except KeyError:
                continue
            now = db.scalar(sa.select(sa.func.clock_timestamp()))
            if not self._available(candidate, row, now):
                continue
            available = True
            if assignment is not None or self._admits(row, keys, now):
                occupied = sum(key.expires_at > now.timestamp() for key in keys)
                eligible.append((occupied, candidate, row, keys, now))
        if not eligible:
            return None, "waiting_node_admission" if available else "waiting_test_node"
        _, candidate, row, keys, now = min(eligible, key=lambda item: item[0])
        return (candidate, row, keys, now), None

    def _review(self, db, order_id: UUID, reason: str) -> str:
        db.execute(outbox.update().where(outbox.c.order_id == order_id).values(
            review_reason=reason,
        ))
        return "review"

    def process(self, order_id: UUID) -> str:
        if self.billing is None:
            return "payments_disabled"
        # Re-read provider before granting or finalizing. Never hold DB locks over HTTP.
        order = self.billing.order(order_id)
        if order is None or order["status"] != "paid" or not order["provider_id"]:
            return "waiting_payment"
        with self.engine.connect() as db:
            job = db.execute(sa.select(outbox).where(
                outbox.c.order_id == order_id,
            )).mappings().one_or_none()
        if job is None:
            return "waiting_payment"
        if order["refunded_kopecks"]:
            return self.process_refund(order_id)
        if job["processed_at"] is not None:
            return "complete"
        if job["review_reason"] is not None:
            return "review"
        payment = self.billing.provider.get(order["provider_id"])
        if payment.refunded and payment.order_id == order_id:
            self.billing.apply(payment)
            return self.process_refund(order_id)
        valid = (
            payment.id == order["provider_id"] and payment.order_id == order_id
            and payment.amount == order["amount_kopecks"] and payment.test is self.test_mode
            and payment.status == "succeeded" and payment.paid and not payment.refunded
            and payment.paid_seconds == order["lava_paid_seconds"]
        )

        with self.engine.begin() as db:
            # One order and one user at a time; all writers follow order -> user -> node.
            row = db.execute(sa.select(orders).where(
                orders.c.id == order_id,
            ).with_for_update()).mappings().one()
            job = db.execute(sa.select(outbox).where(
                outbox.c.order_id == order_id,
            ).with_for_update()).mappings().one()
            if row["refunded_kopecks"]:
                return "waiting_refund"
            if job["processed_at"] is not None:
                return "complete"
            if job["review_reason"] is not None:
                return "review"
            if (not valid or not self.billing.matches(row) or row["status"] != "paid"
                    or row["provider_id"] != payment.id):
                return self._review(db, order_id, "payment_not_verified")
            user_id = row["user_id"]
            customer = db.execute(sa.select(users).where(
                users.c.id == user_id,
            ).with_for_update()).mappings().one()
            if customer["blocked"]:
                return self._review(db, order_id, "customer_blocked")
            # A revoke/block is a permanent fence for earlier purchase intents.
            # Ordinary subscription renewals change the revision, not this epoch.
            if row["access_epoch"] != customer["access_epoch"]:
                return self._review(db, order_id, "customer_access_epoch_changed")
            if db.scalar(sa.select(pending_revocation(user_id))):
                return "waiting_revocation_ack"
            if db.scalar(sa.select(pending_key_reissue(user_id))):
                return "waiting_key_reissue"
            if db.scalar(sa.select(prepared_trial(user_id))):
                return "waiting_previous_trial"
            if db.scalar(sa.select(prepared_paid_order(user_id, exclude=order_id))):
                return "waiting_previous_order"
            if db.scalar(sa.select(prepared_grant(user_id))):
                return "waiting_previous_order"
            return self._advance(db, row, job, outbox, outbox.c.order_id, order_id)

    def process_refund(self, order_id: UUID) -> str:
        with self.engine.begin() as db:
            order = db.execute(sa.select(orders).where(
                orders.c.id == order_id,
            ).with_for_update()).mappings().one_or_none()
            if (order is None or order["provider_test"] is not self.test_mode
                    or (self.billing is not None and not self.billing.matches(order))
                    or order["status"] != "paid" or not order["refunded_kopecks"]):
                return "waiting_refund"
            job = db.execute(sa.select(outbox).where(
                outbox.c.order_id == order_id,
            ).with_for_update()).mappings().one()
            if job["refund_reconciled_at"] is not None:
                return "refund_reconciled"
            partial = order["refunded_kopecks"] < order["amount_kopecks"]
            if partial and (job["node_revision"] is None or job["processed_at"] is not None):
                return self._review(db, order_id, "partial_refund")
            changes = {"refund_reconciled_at": sa.func.now(),
                       "review_reason": "partial_refund" if partial else None}
            if job["node_revision"] is not None:
                result = self._revert_refunded_access(db, order, job)
                if result is None:
                    return self._review(db, order_id, "refund_access_requires_review")
                changes.update(refund_node_id=result[0], refund_node_revision=result[1])
            db.execute(outbox.update().where(outbox.c.order_id == order_id).values(**changes))
            return "refund_reconciled"

    def _revert_refunded_access(self, db, order, job):
        user_id = order["user_id"]
        revision = db.scalar(sa.select(users.c.access_revision).where(
            users.c.id == user_id,
        ).with_for_update())
        if revision != job["target_access_revision"]:
            return None
        subscription = db.execute(sa.select(subscriptions).where(
            subscriptions.c.user_id == user_id,
        ).with_for_update()).mappings().one_or_none()
        expected = job["target_expires_at"] if job["processed_at"] else job["prior_expires_at"]
        if (subscription is None) != (expected is None):
            return None
        if subscription is not None and (
            subscription["revoked_at"] is not None or subscription["expires_at"] != expected
        ):
            return None
        assignment = db.execute(sa.select(assignments).where(
            assignments.c.user_id == user_id,
        )).mappings().one_or_none()
        if assignment is None:
            return None
        node_id = assignment["node_id"]
        node, keys = self.control.locked_snapshot(db, node_id)
        if (node["test_fulfillment"] is not self.test_mode
                or node_id not in {item.node_id for item in self.pool}):
            return None
        current = next((key for key in keys if key.key_id == assignment["key_id"]), None)
        if current is None or current.expires_at != int(job["target_expires_at"].timestamp()):
            return None
        config = self.cipher.decrypt(bytes(assignment["encrypted_config"]))
        if urlsplit(config.decode("ascii")).username != str(current.secret):
            return None
        target = tuple(key for key in keys if key.key_id != current.key_id)
        if job["prior_expires_at"] is not None:
            target += (Credential(
                current.key_id, current.secret, int(job["prior_expires_at"].timestamp()),
            ),)
        new_revision = self.control.publish_in_transaction(
            db, node_id, node["desired_revision"], target,
        )
        if job["prior_expires_at"] is None:
            db.execute(assignments.delete().where(assignments.c.user_id == user_id))
            db.execute(subscriptions.delete().where(subscriptions.c.user_id == user_id))
        elif job["processed_at"] is not None:
            db.execute(subscriptions.update().where(subscriptions.c.user_id == user_id).values(
                expires_at=job["prior_expires_at"], plan_name=job["prior_plan_name"],
            ))
        db.execute(users.update().where(users.c.id == user_id).values(
            access_revision=users.c.access_revision + 1,
        ))
        return node_id, new_revision

    def process_manual(self, grant_id: UUID) -> str:
        # A partner bonus is not an ordinary free grant. Reverify its source
        # payment before preparing and finalizing; never hold locks over HTTP.
        with self.engine.connect() as db:
            source = db.execute(sa.select(
                awards.c.order_id, orders.c.provider_id, orders.c.amount_kopecks,
            ).join(orders, orders.c.id == awards.c.order_id).where(
                awards.c.grant_id == grant_id,
            )).one_or_none()
        verified = False
        if source is not None:
            if self.billing is None:
                return "payments_disabled"
            if self.billing.order(source.order_id) is None:
                return "waiting_payment_mode"
            if source.provider_id is not None:
                payment = self.billing.provider.get(source.provider_id)
                verified = (
                    payment.id == source.provider_id and payment.order_id == source.order_id
                    and payment.amount == source.amount_kopecks and payment.test is self.test_mode
                    and payment.paid and payment.status == "succeeded" and not payment.refunded
                )
        with self.engine.begin() as db:
            if source is not None:
                db.execute(sa.select(orders.c.id).where(
                    orders.c.id == source.order_id,
                ).with_for_update()).scalar_one()
                verified = verified and bool(db.scalar(sa.select(sa.exists(
                    sa.select(1).select_from(orders.join(outbox)).where(
                        orders.c.id == source.order_id, qualified_order(self.test_mode),
                        self.billing.scope(),
                    )
                ))))
            job = db.execute(sa.select(grants).where(
                grants.c.id == grant_id,
            ).with_for_update()).mappings().one_or_none()
            if job is None or job["confirmed_at"] is None or job["canceled_at"] is not None:
                return "waiting_confirmation"
            if job["processed_at"] is not None:
                return "complete"
            if job["review_reason"] is not None:
                return "review"
            user_id = job["user_id"]
            customer = db.execute(sa.select(users).where(
                users.c.id == user_id,
            ).with_for_update()).mappings().one()
            def review(reason):
                db.execute(grants.update().where(grants.c.id == grant_id).values(
                    review_reason=reason,
                ))
                return "review"
            if customer["blocked"]:
                return review("customer_blocked")
            if source is not None and not verified:
                return review("referral_payment_requires_review")
            expected = job["access_revision"] + (1 if job["node_revision"] is not None else 0)
            if customer["access_revision"] != expected:
                return review("customer_access_changed")
            if db.scalar(sa.select(pending_revocation(user_id))):
                return "waiting_revocation_ack"
            if db.scalar(sa.select(pending_key_reissue(user_id))):
                return "waiting_key_reissue"
            if db.scalar(sa.select(prepared_trial(user_id))):
                return "waiting_previous_trial"
            if db.scalar(sa.select(prepared_paid_order(user_id))):
                return "waiting_previous_order"
            return self._advance(
                db, job, job, grants, grants.c.id, grant_id, reactivate=source is None,
            )

    def process_trial(self, user_id: int) -> str:
        with self.engine.begin() as db:
            trial = db.execute(sa.select(trials).where(
                trials.c.user_id == user_id,
            ).with_for_update()).mappings().one_or_none()
            if trial is None:
                return "waiting_trial"
            if trial["processed_at"] is not None:
                return "complete"
            if trial["review_reason"] is not None:
                return "review"
            customer = db.execute(sa.select(users).where(
                users.c.id == user_id,
            ).with_for_update()).mappings().one()
            preparing = trial["node_revision"] is None
            expected = trial["access_revision"] + (not preparing)
            if (customer["blocked"] or customer["access_revision"] != expected
                    or (preparing and db.scalar(sa.select(has_access_history(user_id))))):
                db.execute(trials.update().where(trials.c.user_id == user_id).values(
                    review_reason="trial_customer_access_changed",
                ))
                return "review"
            return self._advance(db, trial, trial, trials, trials.c.user_id, user_id)

    def process_reissue(self, reissue_id: int) -> str:
        with self.engine.begin() as db:
            match = key_reissues.c.id == reissue_id
            job = db.execute(sa.select(key_reissues).where(
                match,
            ).with_for_update()).mappings().one_or_none()
            if job is None or job["processed_at"] is not None:
                return "complete"
            if job["review_reason"] is not None:
                return "review"
            user_id = job["user_id"]
            user = db.execute(sa.select(users).where(
                users.c.id == user_id,
            ).with_for_update()).mappings().one()
            now = db.scalar(sa.select(sa.func.clock_timestamp()))
            active = (subscriptions.c.user_id == user_id) & (
                subscriptions.c.expires_at > now
            ) & subscriptions.c.revoked_at.is_(None)
            expiry = db.scalar(sa.select(subscriptions.c.expires_at).where(
                active,
            ).with_for_update())
            assigned = db.execute(sa.select(assignments).where(
                assignments.c.user_id == user_id, assignments.c.key_id == job["key_id"],
                assignments.c.node_id == job["node_id"],
            )).mappings().one_or_none()
            if (user["blocked"] or user["access_revision"] != job["access_revision"]
                    or assigned is None or expiry is None):
                db.execute(key_reissues.update().where(match).values(
                    review_reason="customer_access_changed",
                ))
                return "review"
            candidate = next((node for node in self.pool if node.node_id == job["node_id"]), None)
            if candidate is None:
                return "waiting_test_node"
            node, keys = self.control.locked_snapshot(db, candidate.node_id)
            credential = next((key for key in keys if key.key_id == job["key_id"]), None)
            if credential is None or credential.expires_at != int(expiry.timestamp()):
                db.execute(key_reissues.update().where(match).values(
                    review_reason="target_credential_changed",
                ))
                return "review"
            if (not self._available(candidate, node, now)
                    or node["applied_revision"] != node["desired_revision"]
                    or node["applied_revision"] < job["node_revision"]
                    or node["last_ack_at"] is None
                    or node["last_ack_at"] < now - timedelta(seconds=candidate.freshness_seconds)):
                return "waiting_ack"
            db.execute(subscriptions.update().where(active).values(
                encrypted_config=assigned["encrypted_config"],
            ))
            db.execute(key_reissues.update().where(match).values(processed_at=now))
            return "complete"

    def _advance(self, db, row, job, job_table, job_key, job_id, *, reactivate=False) -> str:
        """Shared desired-state and fresh ACK transition for paid and manual requests."""
        user_id = row["user_id"]

        def review(reason):
            db.execute(job_table.update().where(job_key == job_id).values(review_reason=reason))
            return "review"

        assignment = db.execute(sa.select(assignments).where(
            assignments.c.user_id == user_id,
        )).mappings().one_or_none()
        previous = db.execute(sa.select(subscriptions).where(
            subscriptions.c.user_id == user_id,
        ).with_for_update()).mappings().one_or_none()
        if previous is not None and previous["revoked_at"] is not None:
            # A newly confirmed manual grant, never a historic payment or a
            # referral/trial, may reopen a cleanly revoked entitlement.
            if (not reactivate or previous["encrypted_config"] is not None
                    or not db.scalar(sa.select(revoked_after(user_id, 0)))
                    or (assignment is not None) != (job["node_revision"] is not None)):
                return review("existing_subscription_requires_review")
            previous = None
        if previous is not None and assignment is None:
            return review("existing_subscription_requires_review")
        selected, reason = self._select_node(db, assignment)
        if selected is None:
            return review(reason) if reason == "node_assignment_changed" else reason
        candidate, node, keys, now = selected
        fresh_since = now - timedelta(seconds=candidate.freshness_seconds)
        current = None
        if assignment is not None:
            current = next((c for c in keys if c.key_id == assignment["key_id"]), None)
            if current is None:
                return review("assigned_key_missing")
            config = self.cipher.decrypt(bytes(assignment["encrypted_config"]))
            if urlsplit(config.decode("ascii")).username != str(current.secret):
                return review("assigned_key_changed")

        if job["node_revision"] is not None:
            if (current is None
                    or current.expires_at != int(job["target_expires_at"].timestamp())
                    or current.expires_at <= now.timestamp()):
                return review("target_credential_changed_or_expired")
            if (node["applied_revision"] != node["desired_revision"]
                    or node["applied_revision"] < job["node_revision"]
                    or node["last_ack_at"] is None or node["last_ack_at"] < fresh_since):
                return "waiting_ack"
            statement = insert(subscriptions).values(
                user_id=user_id, plan_name=row["plan_name"],
                expires_at=job["target_expires_at"], revoked_at=None,
                encrypted_config=assignment["encrypted_config"],
            ).on_conflict_do_update(index_elements=[subscriptions.c.user_id], set_={
                "plan_name": row["plan_name"], "expires_at": job["target_expires_at"],
                "encrypted_config": assignment["encrypted_config"], "revoked_at": None,
            })
            db.execute(statement)
            access_revision = db.execute(users.update().where(users.c.id == user_id).values(
                access_revision=users.c.access_revision + 1,
            ).returning(users.c.access_revision)).scalar_one()
            completion = {"processed_at": sa.func.now()}
            if job_table is outbox:
                completion["target_access_revision"] = access_revision
            db.execute(job_table.update().where(job_key == job_id).values(**completion))
            return "complete"

        if previous is not None:
            if current is None or current.expires_at != int(previous["expires_at"].timestamp()):
                return review("subscription_key_mismatch")
        elif assignment is not None:
            return review("assignment_without_subscription")
        # Expired subscriptions also consume a fresh slot when renewed.
        if (current is None or current.expires_at <= now.timestamp()) and not self._admits(
            node, keys, now,
        ):
            return "waiting_node_admission"
        try:
            base = max(now, previous["expires_at"]) if previous is not None else now
            paid_seconds = row.get("lava_paid_seconds")
            duration = (timedelta(seconds=paid_seconds) if paid_seconds is not None
                        else timedelta(days=row["duration_days"]))
            expiry = datetime.fromtimestamp(int((base + duration).timestamp()), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return review("invalid_subscription_duration")
        if current is None:
            credential = Credential(uuid4(), uuid4(), int(expiry.timestamp()))
            db.execute(assignments.insert().values(
                user_id=user_id, node_id=candidate.node_id, key_id=credential.key_id,
                encrypted_config=self.cipher.encrypt(candidate.config(credential.secret)),
            ))
        else:
            credential = Credential(current.key_id, current.secret, int(expiry.timestamp()))
        target = tuple(c for c in keys if c.key_id != credential.key_id) + (credential,)
        revision = self.control.publish_in_transaction(
            db, candidate.node_id, node["desired_revision"], target,
        )
        access_revision = db.execute(users.update().where(users.c.id == user_id).values(
            access_revision=users.c.access_revision + 1,
        ).returning(users.c.access_revision)).scalar_one()
        preparation = {"node_revision": revision, "target_expires_at": expiry}
        if job_table is outbox:
            preparation.update(
                target_access_revision=access_revision,
                prior_expires_at=previous["expires_at"] if previous is not None else None,
                prior_plan_name=previous["plan_name"] if previous is not None else None,
            )
        db.execute(job_table.update().where(job_key == job_id).values(**preparation))
        return "waiting_ack"

    def run_due(self, *, limit: int = 20, retry_seconds: int = 60) -> int:
        reissues = self._run_due(
            key_reissues, key_reissues.c.id, self.process_reissue, limit, retry_seconds,
            key_reissues.c.processed_at.is_(None),
        )
        order_scope = (self.billing.scope() if self.billing is not None
                       else orders.c.provider_test == self.test_mode)
        owned = sa.exists(sa.select(1).where(orders.c.id == outbox.c.order_id, order_scope))
        refunded = sa.exists(sa.select(1).where(
            orders.c.id == outbox.c.order_id, orders.c.refunded_kopecks > 0,
        ))
        refunds = self._run_due(outbox, outbox.c.order_id, self.process_refund, limit,
                                retry_seconds, owned, refunded,
                                outbox.c.refund_reconciled_at.is_(None))
        paid = 0
        if self.billing is not None:
            paid = self._run_due(outbox, outbox.c.order_id, self.process, limit, retry_seconds,
                                 owned, ~refunded, outbox.c.processed_at.is_(None))
        manual = self._run_due(grants, grants.c.id, self.process_manual, limit, retry_seconds,
                               grants.c.confirmed_at.is_not(None), grants.c.processed_at.is_(None))
        trial = self._run_due(
            trials, trials.c.user_id, self.process_trial, limit, retry_seconds,
            trials.c.processed_at.is_(None),
        )
        return paid + manual + refunds + trial + reissues

    def _run_due(self, table, key, process, limit, retry_seconds, *conditions) -> int:
        if not 1 <= limit <= 100 or not 1 <= retry_seconds <= 3600:
            raise ValueError("Invalid fulfillment worker limits")
        with self.engine.begin() as db:
            ids = db.execute(sa.select(key).where(
                table.c.review_reason.is_(None),
                table.c.next_attempt <= sa.func.now(), *conditions,
            ).order_by(table.c.next_attempt, key).limit(limit)
                .with_for_update(skip_locked=True)).scalars().all()
            if ids:
                db.execute(table.update().where(key.in_(ids)).values(
                    next_attempt=datetime.now(timezone.utc) + timedelta(seconds=retry_seconds),
                ))
        for order_id in ids:
            try:
                process(order_id)
            except Exception:
                # Exceptions may contain decrypted configuration; only log opaque order ID.
                log.warning("VPN fulfillment retry required for order %s", order_id)
        return len(ids)


def cycle_heartbeat(path: Path | None) -> None:
    if path is not None:
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(b"ok\n")
        temporary.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description="VPN fulfillment worker")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if args.check_config:
        try:
            run_from_env(check_only=True)
        except Exception:
            raise SystemExit("Fulfillment configuration or database check failed") from None
        print("Fulfillment configuration and node registration verified")
        return
    run_from_env(check_only=False)


def run_from_env(*, check_only: bool) -> None:
    test_mode = payment_test_mode()
    prefix = "VPN_TEST" if test_mode else "VPN_LIVE"
    if os.environ.get(f"{prefix}_FULFILLMENT_ENABLED") != "1":
        raise RuntimeError("Fulfillment disabled for selected mode")
    freshness = int(os.environ.get("VPN_NODE_FRESHNESS_SECONDS", "120"))
    configured = os.environ.get(f"{prefix}_NODES_JSON", "").strip()
    if configured:
        templates = json.loads(configured)
        if not isinstance(templates, dict):
            raise ValueError("Invalid test node pool")
        node = tuple(TestNode(UUID(key), value, freshness) for key, value in templates.items())
    else:
        node = TestNode(
            UUID(os.environ[f"{prefix}_NODE_ID"]), os.environ[f"{prefix}_CONFIG_TEMPLATE"],
            freshness,
        )
    interval = int(os.environ.get("FULFILLMENT_POLL_SECONDS", "15"))
    if not 1 <= interval <= 3600:
        raise ValueError("Invalid fulfillment polling interval")
    billing = (None if os.environ.get(f"{prefix}_MANUAL_ONLY") == "1"
               else billing_registry_from_env())
    engine = billing.engine if billing else sa.create_engine(
        os.environ["DATABASE_URL"], hide_parameters=True, pool_pre_ping=True,
    )
    try:
        worker = Fulfillment(
            billing, ControlStore(engine, Fernet(os.environ["CONTROL_ENCRYPTION_KEY"])),
            Fernet(os.environ["VPN_CONFIG_KEY"]), node, test_mode=test_mode,
        )
        if check_only:
            with engine.connect() as db:
                configured_ids = {candidate.node_id for candidate in worker.pool}
                enrolled = set(db.scalars(sa.select(nodes.c.id).where(
                    nodes.c.id.in_(configured_ids), nodes.c.test_fulfillment == test_mode,
                    nodes.c.token_digest.is_not(None),
                )))
                if enrolled != configured_ids:
                    raise ValueError("Invalid node registration for selected mode")
            return
        filename = os.environ.get("VPN_FULFILLMENT_HEARTBEAT")
        heartbeat = Path(filename) if filename else None
        while True:
            worker.run_due(retry_seconds=interval)
            cycle_heartbeat(heartbeat)
            time.sleep(interval)
    finally:
        if billing is not None:
            billing.close()
        else:
            engine.dispose()


if __name__ == "__main__":
    main()
