import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import create_async_engine

from tudasudavpn.bot_store import metadata as bot_metadata
from tudasudavpn.control_store import ControlStore, nodes, settings_events
from tudasudavpn.control_store import metadata as node_metadata
from tudasudavpn.fulfillment import metadata as assignment_metadata
from tudasudavpn.node_admin import NodeAdmin, NodeConflict, metrics_text
from tudasudavpn.vpn import Credential


def test_node_settings_audit_health_and_active_capacity():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")

    async def scenario():
        engine = create_async_engine(url, hide_parameters=True)
        schema = f"node_admin_test_{uuid4().hex}"
        isolated = engine.execution_options(schema_translate_map={None: schema})
        cipher = Fernet(Fernet.generate_key())
        node_id = uuid4()
        now = datetime.now(timezone.utc)
        valid = Credential(uuid4(), uuid4(), int((now + timedelta(days=1)).timestamp()))
        expired = Credential(uuid4(), uuid4(), int((now - timedelta(days=1)).timestamp()))
        control = ControlStore(isolated.sync_engine, cipher)

        def seed(db):
            for meta in (node_metadata, bot_metadata, assignment_metadata):
                meta.create_all(db)
            db.execute(nodes.insert().values(
                id=node_id, token_digest=b"x" * 32, last_seen=sa.func.now(),
            ))
            control.publish_in_transaction(db, node_id, 0, (valid, expired))

        try:
            async with engine.begin() as db:
                await db.execute(sa.schema.CreateSchema(schema))
            async with isolated.begin() as db:
                await db.run_sync(seed)
            admin = NodeAdmin(isolated, cipher)
            card = await admin.card(node_id)
            assert card.active_keys == 1
            assert card.health() == "sync_pending"
            assert (await NodeAdmin(isolated).card(node_id)).active_keys is None
            assert len(await admin.list_nodes(0, 10)) == 1
            assert await admin.edit(123, node_id, 1, "Test", 1) == 2
            assert await admin.maintenance(123, node_id, 2, True) == 3
            with pytest.raises(NodeConflict):
                await admin.maintenance(123, node_id, 2, False)
            with pytest.raises(ValueError):
                await admin.edit(123, node_id, 3, "Test", 0)
            card = await admin.card(node_id)
            assert card.capacity == 1 and card.maintenance
            assert card.active_keys == 1 and card.desired == 1
            async with isolated.begin() as db:
                await db.execute(nodes.update().where(nodes.c.id == node_id).values(
                    applied_revision=1, last_ack_at=sa.func.now(),
                ))
                events = (await db.execute(sa.select(
                    settings_events.c.details,
                ).order_by(settings_events.c.revision))).scalars().all()
                assert events[0]["after"] == {"label": "Test", "capacity": 1}
                assert events[1]["after"] == {"maintenance": True}
            assert (await admin.card(node_id)).health() == "synced"
            async with isolated.begin() as db:
                await db.execute(nodes.update().where(nodes.c.id == node_id).values(
                    metrics={"sync_ok": True, "cpu_basis_points": 4230,
                             "ram_total": 1024, "ram_available": 256},
                    metrics_received_at=sa.func.clock_timestamp(),
                ))
            card = await admin.card(node_id)
            display = metrics_text(card, 120)
            assert "CPU: 42.3%" in display and "RAM (оценка): 768 Б" in display
            assert "Сетевой интерфейс: нет данных" in display
            assert "устарели" in metrics_text(
                card, 120, now=card.metrics_received_at + timedelta(seconds=121),
            )
        finally:
            try:
                async with engine.begin() as db:
                    await db.execute(sa.schema.DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(scenario())
