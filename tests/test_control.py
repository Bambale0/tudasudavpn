import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from tudasudavpn.control_api import create_app
from tudasudavpn.control_store import ControlStore, RevisionConflict, events, nodes
from tudasudavpn.vpn import Credential


@pytest.fixture
def store():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("PostgreSQL integration database not configured")
    engine = sa.create_engine(url, hide_parameters=True)
    # CI runs migrations before tests. Each test registers fresh opaque nodes.
    yield ControlStore(engine, Fernet(Fernet.generate_key()))
    engine.dispose()


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_cross_node_access_and_initial_snapshot(store):
    a, b = store.register(), store.register()
    client = TestClient(create_app(store))
    path = f"/v1/nodes/{a.node_id}"
    assert client.get(path + "/desired", headers=auth(b.token)).status_code == 401
    assert client.post(path + "/ack", headers=auth(b.token), json={"revision": 1}
                       ).status_code == 401
    assert client.get(path + "/desired").status_code == 401
    assert client.get(path + "/desired", headers=auth(a.token)).status_code == 204


def test_publish_ack_and_encryption(store):
    reg = store.register()
    key = Credential(uuid4(), uuid4(), 4102444800)
    assert store.publish(reg.node_id, 0, (key,)) == 1
    assert store.publish(reg.node_id, 1, (key,)) == 1
    client = TestClient(create_app(store))
    path = f"/v1/nodes/{reg.node_id}"
    result = client.get(path + "/desired", headers=auth(reg.token))
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["credentials"][0]["secret"] == str(key.secret)
    assert client.post(path + "/ack", headers=auth(reg.token), json={"revision": 2}
                       ).status_code == 409
    for _ in range(2):
        assert client.post(path + "/ack", headers=auth(reg.token), json={"revision": 1}
                           ).status_code == 204
    assert store.publish(reg.node_id, 1, ()) == 2
    store.acknowledge(reg.node_id, reg.token, 2)
    store.acknowledge(reg.node_id, reg.token, 1)
    with store.engine.connect() as db:
        row = db.execute(sa.select(nodes).where(nodes.c.id == reg.node_id)).mappings().one()
        assert row["applied_revision"] == 2
        assert reg.token.encode() not in bytes(row["token_digest"])
        assert str(key.secret).encode() not in bytes(row["snapshot"])
        actions = db.execute(sa.select(events.c.action).where(
            events.c.node_id == reg.node_id,
        ).order_by(events.c.id)).scalars().all()
        assert actions == ["register", "publish", "acknowledge", "publish", "acknowledge"]


def test_concurrent_publish_compare_and_swap(store):
    reg = store.register()

    def publish(_):
        try:
            return store.publish(reg.node_id, 0, (Credential(uuid4(), uuid4(), 4102444800),))
        except RevisionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, range(2)))
    assert results.count(1) == 1
    assert results.count("conflict") == 1


def test_rotation_and_revocation(store):
    reg = store.register()
    client = TestClient(create_app(store))
    path = f"/v1/nodes/{reg.node_id}"
    fresh = store.rotate_token(reg.node_id)
    assert fresh.token != reg.token
    assert client.get(path + "/desired", headers=auth(reg.token)).status_code == 401
    assert client.get(path + "/desired", headers=auth(fresh.token)).status_code == 204
    store.revoke_token(reg.node_id)
    store.revoke_token(reg.node_id)
    assert client.get(path + "/desired", headers=auth(fresh.token)).status_code == 401
    assert client.post(path + "/ack", headers=auth(fresh.token), json={"revision": 1}
                       ).status_code == 401
    with store.engine.connect() as db:
        actions = db.execute(sa.select(events.c.action).where(
            events.c.node_id == reg.node_id,
        ).order_by(events.c.id)).scalars().all()
        assert actions == ["register", "rotate_token", "revoke_token"]


def test_expiry_change_creates_revision(store):
    reg = store.register()
    key = Credential(uuid4(), uuid4(), 4102444800)
    store.publish(reg.node_id, 0, (key,))
    extended = Credential(key.key_id, key.secret, 4102444900)
    assert store.publish(reg.node_id, 1, (extended,)) == 2
    snapshot = store.fetch(reg.node_id, reg.token)
    assert snapshot.credentials == (extended,)


def test_metrics_scope_validation_and_token_rotation(store):
    reg, other = store.register(), store.register()
    client = TestClient(create_app(store))
    path = f"/v1/nodes/{reg.node_id}/metrics"
    sample = {"sync_ok": False, "cpu_basis_points": 5000,
              "ram_total": 1024, "ram_available": 256}
    assert client.post(path, headers=auth(other.token), json=sample).status_code == 401
    assert client.post(path, json=sample).status_code == 401
    for invalid in (
        {**sample, "cpu_basis_points": 10001}, {**sample, "ram_available": 2048},
        {**sample, "sync_ok": 1}, {**sample, "unexpected": "field"},
        {**sample, "rx_bytes": 1}, {**sample, "disk_total": 1024},
    ):
        assert client.post(path, headers=auth(reg.token), json=invalid).status_code == 422
    response = client.post(path, headers=auth(reg.token), json=sample)
    assert response.status_code == 204 and response.headers["cache-control"] == "no-store"
    with store.engine.connect() as db:
        row = db.execute(sa.select(nodes).where(nodes.c.id == reg.node_id)).mappings().one()
        assert row["metrics"]["cpu_basis_points"] == 5000
        assert row["metrics_received_at"] is not None
        assert row["last_seen"] is None and row["last_ack_at"] is None
        assert row["applied_revision"] == 0
    fresh = store.rotate_token(reg.node_id)
    with store.engine.connect() as db:
        row = db.execute(sa.select(nodes).where(nodes.c.id == reg.node_id)).mappings().one()
        assert row["metrics"] is None and row["metrics_received_at"] is None
    assert client.post(path, headers=auth(reg.token), json=sample).status_code == 401
    assert client.post(path, headers=auth(fresh.token), json=sample).status_code == 204
    store.revoke_token(reg.node_id)
    assert client.post(path, headers=auth(fresh.token), json=sample).status_code == 401
