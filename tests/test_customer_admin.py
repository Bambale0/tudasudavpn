import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import BotStore, subscriptions, users
from tudasudavpn.bot_store import metadata as bot_metadata
from tudasudavpn.control_store import ControlStore, nodes
from tudasudavpn.control_store import metadata as node_metadata
from tudasudavpn.customer_admin import AccessConflict, CustomerAdmin, access_events
from tudasudavpn.fulfillment import assignments
from tudasudavpn.fulfillment import metadata as assignment_metadata
from tudasudavpn.vpn import Credential


def test_customer_block_revokes_managed_key_and_preserves_audit():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"customer_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        cipher = Fernet(Fernet.generate_key())
        node_id = uuid4()
        expiry = datetime.now(timezone.utc) + timedelta(days=30)
        key = Credential(uuid4(), uuid4(), int(expiry.timestamp()))
        other = Credential(uuid4(), uuid4(), int(expiry.timestamp()))
        control = ControlStore(isolated.sync_engine, cipher)

        def seed(db):
            for meta in (node_metadata, bot_metadata, assignment_metadata):
                meta.create_all(db)
            db.execute(users.insert(), [{"id": 123}, {"id": 456}])
            db.execute(nodes.insert().values(id=node_id, token_digest=b"x" * 32))
            control.publish_in_transaction(db, node_id, 0, (key, other))
            db.execute(assignments.insert().values(
                user_id=123, node_id=node_id, key_id=key.key_id,
                encrypted_config=b"synthetic",
            ))
            db.execute(subscriptions.insert().values(
                user_id=123, plan_name="Example", expires_at=expiry,
                encrypted_config=b"synthetic",
            ))

        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(seed)
            admin = CustomerAdmin(isolated, cipher)
            store = BotStore(isolated)
            card = await admin.card(123)
            assert card.assigned and not card.customer.blocked
            assert len(await admin.list_users(0, 10)) == 2
            assert await store.active_config(123) == b"synthetic"
            assert await admin.change(999, 123, 1, "block") == 2
            assert await store.active_config(123) is None
            card = await admin.card(123)
            assert card.customer.blocked and card.revoked and not card.assigned
            assert card.pending_revocation
            with pytest.raises(AccessConflict):
                await admin.change(999, 123, 1, "unblock")
            async with isolated.begin() as db:
                def observe(connection):
                    row, keys = control.locked_snapshot(connection, node_id)
                    assert keys == (other,)
                    return row["desired_revision"]
                revision = await db.run_sync(observe)
                await db.execute(nodes.update().where(nodes.c.id == node_id).values(
                    applied_revision=revision,
                ))
            assert not (await admin.card(123)).pending_revocation
            assert await admin.change(999, 123, 2, "unblock") == 3
            assert not (await admin.card(123)).customer.blocked
            assert await store.active_config(123) is None
            async with isolated.connect() as db:
                events = (await db.execute(
                    sa.select(access_events.c.action).order_by(access_events.c.id)
                )).scalars().all()
                assert events == ["block", "unblock"]
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())
