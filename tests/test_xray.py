import json
from unittest.mock import patch
from uuid import uuid4

import pytest

from tudasudavpn.vpn import Credential, NodeError
from tudasudavpn.xray import XrayBackend


def test_list_parses_typed_account():
    node = XrayBackend("xray", 8080, "managed")
    key = Credential(uuid4(), uuid4(), 4102444800)
    payload = {"users": [{"email": key.email, "account": {
        "_TypedMessage_": "xray.proxy.vless.Account", "id": str(key.secret),
        "flow": "xtls-rprx-vision",
    }}]}
    with patch.object(XrayBackend, "_run", return_value=json.dumps(payload)):
        assert node.list_users() == {key.email: key.secret}


@pytest.mark.parametrize("payload", ["garbage", "[]", '{"error":"failed"}', '{"users":null}'])
def test_bad_observation_fails_closed(payload):
    node = XrayBackend("xray", 8080, "managed")
    with patch.object(XrayBackend, "_run", return_value=payload):
        with pytest.raises(NodeError):
            node.list_users()


def test_zero_exit_does_not_confirm_add():
    node = XrayBackend("xray", 8080, "managed")
    key = Credential(uuid4(), uuid4(), 4102444800)
    with patch.object(XrayBackend, "_run", side_effect=["Added 0 user(s) in total.", "{}"]):
        with pytest.raises(NodeError, match="confirm"):
            node.add(key)


def test_refuse_removal_of_unmanaged_user():
    node = XrayBackend("xray", 8080, "managed")
    with patch.object(XrayBackend, "_run") as run:
        with pytest.raises(NodeError):
            node.remove("operator@example.invalid")
        run.assert_not_called()
