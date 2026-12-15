from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from tudasudavpn.node_agent import ControlClient, Desired, tick
from tudasudavpn.vpn import NodeError


def test_ack_only_after_verified_apply():
    control, state, backend = Mock(), Mock(), Mock()
    control.fetch.return_value = Desired(revision=1, credentials=[])
    state.save.return_value = True
    state.apply.side_effect = NodeError("failed")
    with pytest.raises(NodeError):
        tick(control, state, backend)
    control.ack.assert_not_called()
    state.apply.side_effect = None
    state.apply.return_value = 1
    tick(control, state, backend)
    control.ack.assert_called_once_with(1)


def test_control_unreachable_reapplies_cache_without_ack():
    control, state, backend = Mock(), Mock(), Mock()
    control.fetch.side_effect = httpx.ConnectError("unavailable")
    with pytest.raises(httpx.ConnectError):
        tick(control, state, backend)
    state.apply.assert_called_once_with(backend)
    control.ack.assert_not_called()


def test_stale_snapshot_rejected():
    control, state, backend = Mock(), Mock(), Mock()
    control.fetch.return_value = Desired(revision=1, credentials=[])
    state.save.return_value = False
    with pytest.raises(NodeError):
        tick(control, state, backend)
    state.apply.assert_called_once_with(backend)
    control.ack.assert_not_called()


@pytest.mark.parametrize("url", ["http://localhost", "https://u:p@localhost", "https://a/b"])
def test_https_origin_only(url):
    with pytest.raises(ValueError):
        ControlClient(url, uuid4(), "test")


def test_http_failure_still_checks_local_expiry():
    control, state, backend = Mock(), Mock(), Mock()
    response = httpx.Response(503, request=httpx.Request("GET", "https://example.invalid"))
    control.fetch.side_effect = httpx.HTTPStatusError(
        "unavailable", request=response.request, response=response,
    )
    with pytest.raises(httpx.HTTPStatusError):
        tick(control, state, backend)
    state.apply.assert_called_once_with(backend)
    control.ack.assert_not_called()


def test_invalid_remote_credential_still_checks_local_expiry():
    control, state, backend = Mock(), Mock(), Mock()
    control.fetch.return_value = Desired.model_validate({
        "revision": 2,
        "credentials": [{"key_id": str(uuid4()), "secret": "invalid", "expires_at": 200}],
    })
    with pytest.raises(ValueError):
        tick(control, state, backend)
    state.save.assert_not_called()
    state.apply.assert_called_once_with(backend)
    control.ack.assert_not_called()


def test_conflicting_remote_revision_still_checks_local_expiry():
    control, state, backend = Mock(), Mock(), Mock()
    control.fetch.return_value = Desired(revision=1, credentials=[])
    state.save.side_effect = ValueError("Conflicting desired state revision")
    with pytest.raises(ValueError):
        tick(control, state, backend)
    state.apply.assert_called_once_with(backend)
    control.ack.assert_not_called()
