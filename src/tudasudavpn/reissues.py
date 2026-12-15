"""Reissue only the requesting customer's managed test VPN credential."""

from uuid import uuid4

import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.ext.asyncio import AsyncEngine

from tudasudavpn.bot_store import key_reissues, pending_key_reissue, subscriptions, users
from tudasudavpn.control_store import ControlStore
from tudasudavpn.fulfillment import assignments, prepared_trial
from tudasudavpn.manual_grants import grants
from tudasudavpn.payments import orders, outbox
from tudasudavpn.vpn import Credential


class ReissueConflict(Exception):
    """The subscription is unmanaged, inactive or already changing."""


class Reissues:
    def __init__(self, engine: AsyncEngine, control_cipher: Fernet, config_cipher: Fernet):
        self.engine = engine
        self.control = ControlStore(engine.sync_engine, control_cipher)
        self.config_cipher = config_cipher

    async def status(self, user_id: int) -> tuple[bool, int | None]:
        async with self.engine.connect() as db:
            pending = await db.scalar(sa.select(pending_key_reissue(user_id)))
            revision = await db.scalar(sa.select(users.c.access_revision).join(
                assignments, assignments.c.user_id == users.c.id,
            ).join(subscriptions, subscriptions.c.user_id == users.c.id).where(
                users.c.id == user_id, ~users.c.blocked,
                subscriptions.c.expires_at > sa.func.now(), subscriptions.c.revoked_at.is_(None),
                subscriptions.c.encrypted_config.is_not(None),
            ))
        return bool(pending), revision

    async def prepare(self, user_id: int, revision: int) -> None:
        async with self.engine.begin() as db:
            await db.run_sync(self._prepare, user_id, revision)

    def _prepare(self, db, user_id: int, revision: int) -> None:
        customer = db.execute(sa.select(users).where(
            users.c.id == user_id,
        ).with_for_update()).mappings().one_or_none()
        if customer is None or customer["blocked"] or customer["access_revision"] != revision:
            raise ReissueConflict
        changing = sa.or_(
            pending_key_reissue(user_id), prepared_trial(user_id),
            sa.exists(sa.select(1).select_from(orders.join(outbox)).where(
                orders.c.user_id == user_id, outbox.c.node_revision.is_not(None),
                outbox.c.processed_at.is_(None), outbox.c.refund_reconciled_at.is_(None),
            )),
            sa.exists(sa.select(1).where(
                grants.c.user_id == user_id, grants.c.node_revision.is_not(None),
                grants.c.processed_at.is_(None),
            )),
        )
        if db.scalar(sa.select(changing)):
            raise ReissueConflict
        subscription = db.execute(sa.select(subscriptions).where(
            subscriptions.c.user_id == user_id, subscriptions.c.revoked_at.is_(None),
            subscriptions.c.expires_at > sa.func.clock_timestamp(),
        ).with_for_update()).mappings().one_or_none()
        assignment = db.execute(sa.select(assignments).where(
            assignments.c.user_id == user_id,
        )).mappings().one_or_none()
        if (subscription is None or assignment is None
                or subscription["encrypted_config"] != assignment["encrypted_config"]):
            raise ReissueConflict
        node_id = assignment["node_id"]
        node, keys = self.control.locked_snapshot(db, node_id)
        old = next((key for key in keys if key.key_id == assignment["key_id"]), None)
        if (not node["test_fulfillment"] or node["token_digest"] is None or old is None
                or old.expires_at != int(subscription["expires_at"].timestamp())
                or node["desired_revision"] != node["applied_revision"]):
            raise ReissueConflict
        try:
            config = self.config_cipher.decrypt(bytes(assignment["encrypted_config"]))
        except InvalidToken:
            raise ReissueConflict from None
        prefix = f"vless://{old.secret}@".encode()
        if not config.startswith(prefix):
            raise ReissueConflict
        new = Credential(uuid4(), uuid4(), old.expires_at)
        replacement = self.config_cipher.encrypt(
            f"vless://{new.secret}@".encode() + config[len(prefix):],
        )
        target = tuple(key for key in keys if key.key_id != old.key_id) + (new,)
        node_revision = self.control.publish_in_transaction(
            db, node_id, node["desired_revision"], target,
        )
        db.execute(assignments.update().where(assignments.c.user_id == user_id).values(
            key_id=new.key_id, encrypted_config=replacement,
        ))
        db.execute(subscriptions.update().where(subscriptions.c.user_id == user_id).values(
            encrypted_config=None,
        ))
        db.execute(users.update().where(users.c.id == user_id).values(
            access_revision=revision + 1,
        ))
        db.execute(key_reissues.insert().values(
            user_id=user_id, key_id=new.key_id, node_id=node_id, node_revision=node_revision,
            access_revision=revision + 1,
        ))
