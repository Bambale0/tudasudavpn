from uuid import uuid4

import pytest

from tudasudavpn.node_state import NodeState
from tudasudavpn.vpn import Credential, NodeError, reconcile


class FakeBackend:
    def __init__(self):
        self.users = {}
        self.actions = []
        self.fail = False

    def list_users(self):
        return dict(self.users)

    def add(self, credential):
        self.users[credential.email] = credential.secret
        self.actions.append("add")
        if self.fail:
            raise NodeError("ambiguous response")

    def remove(self, email):
        del self.users[email]
        self.actions.append("remove")


def test_provision_is_idempotent():
    node = FakeBackend()
    key = Credential(uuid4(), uuid4(), 4102444800)
    reconcile(node, (key,))
    reconcile(node, (key,))
    assert node.actions == ["add"]
    assert node.users == {key.email: key.secret}


def test_rotate_and_revoke():
    node = FakeBackend()
    first = Credential(uuid4(), uuid4(), 4102444800)
    second = Credential(first.key_id, uuid4(), 4102444800)
    reconcile(node, (first,))
    reconcile(node, (second,))
    assert node.users == {second.email: second.secret}
    reconcile(node, ())
    assert not node.users


def test_unmanaged_user_fails_closed():
    node = FakeBackend()
    node.users["operator@example.invalid"] = uuid4()
    with pytest.raises(NodeError, match="Unmanaged"):
        reconcile(node, ())
    assert not node.actions


def test_duplicate_credential_rejected():
    node = FakeBackend()
    key = Credential(uuid4(), uuid4(), 4102444800)
    with pytest.raises(ValueError):
        reconcile(node, (key, Credential(uuid4(), key.secret, 4102444800)))
    assert not node.actions


def test_durable_retry_and_restart(tmp_path):
    path = tmp_path / "state.db"
    state = NodeState(path)
    node = FakeBackend()
    key = Credential(uuid4(), uuid4(), 4102444800)
    assert state.save(1, (key,))
    node.fail = True
    with pytest.raises(NodeError):
        state.apply(node)
    node.fail = False
    state = NodeState(path)
    assert state.apply(node) == 1
    assert node.actions == ["add"]
    node.users.clear()  # Xray restarted; restore desired state.
    assert state.apply(node) == 1
    assert node.users == {key.email: key.secret}


def test_revision_and_uninitialized_state(tmp_path):
    state = NodeState(tmp_path / "state.db")
    node = FakeBackend()
    key = Credential(uuid4(), uuid4(), 4102444800)
    node.users[key.email] = key.secret
    assert state.apply(node) is None
    assert node.users
    assert state.save(2, ())
    assert not state.save(1, (key,))
    with pytest.raises(ValueError, match="Conflicting"):
        state.save(2, (key,))
    assert state.apply(node) == 2
    assert not node.users


def test_secrets_not_in_repr():
    key = Credential(uuid4(), uuid4(), 4102444800)
    assert str(key.secret) not in repr(key)
