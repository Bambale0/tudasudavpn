from unittest.mock import patch
from uuid import uuid4

import pytest

from tudasudavpn.node_state import NodeState
from tudasudavpn.vpn import Credential, NodeError


class Backend:
    def __init__(self):
        self.users = {}
        self.fail = False

    def list_users(self):
        if self.fail:
            raise NodeError("unavailable")
        return dict(self.users)

    def add(self, credential):
        self.users[credential.email] = credential.secret

    def remove(self, email):
        del self.users[email]


def test_expiry_survives_restart_and_backward_clock(tmp_path):
    path = tmp_path / "node.db"
    state = NodeState(path)
    node = Backend()
    key = Credential(uuid4(), uuid4(), 200)
    state.save(1, (key,))
    with patch("tudasudavpn.node_state.time.time", return_value=199):
        state.apply(node)
    assert key.email in node.users
    with patch("tudasudavpn.node_state.time.time", return_value=200):
        NodeState(path).apply(node)
    assert not node.users
    with patch("tudasudavpn.node_state.time.time", return_value=150):
        NodeState(path).apply(node)
    assert not node.users


def test_expiry_observation_persists_even_if_xray_down(tmp_path):
    state = NodeState(tmp_path / "node.db")
    node = Backend()
    key = Credential(uuid4(), uuid4(), 200)
    state.save(1, (key,))
    node.fail = True
    with patch("tudasudavpn.node_state.time.time", return_value=201):
        with pytest.raises(NodeError):
            state.apply(node)
    node.fail = False
    with patch("tudasudavpn.node_state.time.time", return_value=199):
        state.apply(node)
    assert not node.users


def test_new_revision_can_extend_expiry(tmp_path):
    state = NodeState(tmp_path / "node.db")
    node = Backend()
    key = Credential(uuid4(), uuid4(), 200)
    state.save(1, (key,))
    with patch("tudasudavpn.node_state.time.time", return_value=200):
        state.apply(node)
        assert not node.users
        state.save(2, (Credential(key.key_id, key.secret, 300),))
        state.apply(node)
        assert key.email in node.users


@pytest.mark.parametrize("expires", [0, -1, True, 1.5, 253402300800])
def test_invalid_expiry(expires):
    with pytest.raises(ValueError):
        Credential(uuid4(), uuid4(), expires)
