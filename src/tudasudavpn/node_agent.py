"""Single-process poll/apply/ack loop. HTTPS only, no redirect or proxy inheritance."""

import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from tudasudavpn.node_metrics import MetricsCollector, NodeMetrics
from tudasudavpn.node_state import NodeState
from tudasudavpn.vpn import Credential, NodeBackend, NodeError
from tudasudavpn.xray import XrayBackend

log = logging.getLogger(__name__)


class RemoteCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_id: UUID
    secret: SecretStr
    expires_at: int = Field(strict=True, ge=1, le=253402300799)


class Desired(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=1, le=2**63 - 1)
    credentials: list[RemoteCredential]


class ControlClient:
    def __init__(self, base_url: str, node_id: UUID, token: str):
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.query or url.fragment or url.path not in ("", "/")):
            raise ValueError("Control URL must be an HTTPS origin")
        self.client = httpx.Client(
            base_url=base_url.rstrip("/"), headers={"Authorization": f"Bearer {token}"},
            timeout=10, follow_redirects=False, trust_env=False,
        )
        self.path = f"/v1/nodes/{node_id}"

    def fetch(self) -> Desired | None:
        response = self.client.get(f"{self.path}/desired")
        if response.status_code == 204:
            return None
        response.raise_for_status()
        return Desired.model_validate(response.json())

    def ack(self, revision: int) -> None:
        self.client.post(f"{self.path}/ack", json={"revision": revision}).raise_for_status()

    def report(self, sample: NodeMetrics) -> None:
        self.client.post(
            f"{self.path}/metrics", json=sample.model_dump(mode="json"), timeout=3,
        ).raise_for_status()


def tick(control: ControlClient, state: NodeState, backend: NodeBackend) -> None:
    try:
        snapshot = control.fetch()
        if snapshot is not None:
            desired = tuple(
                Credential(c.key_id, UUID(c.secret.get_secret_value()), c.expires_at)
                for c in snapshot.credentials
            )
            if not state.save(snapshot.revision, desired):
                raise NodeError("Central revision older than local revision")
    except (httpx.HTTPError, ValueError, NodeError):
        # Apply expiration from trusted local state even if the remote state is invalid.
        state.apply(backend)
        raise
    if snapshot is None:
        state.apply(backend)
        return
    revision = state.apply(backend)
    if revision != snapshot.revision:
        raise NodeError("Applied revision changed during synchronization")
    control.ack(revision)


def cycle(control, state, backend, collector: MetricsCollector | None = None) -> None:
    sync_ok = False
    try:
        tick(control, state, backend)
        sync_ok = True
    except Exception:
        # Exceptions and response bodies can contain credentials. Never print them.
        log.warning("node_sync_failed")
    if collector is not None:
        try:
            control.report(collector.sample(sync_ok))
        except Exception:
            log.warning("node_metrics_failed")


def configure_collector(
    disk_path: Path, enabled: bool, interface: str | None,
) -> MetricsCollector | None:
    if not enabled:
        return None
    try:
        return MetricsCollector(disk_path, interface)
    except ValueError:
        # A bad optional interface must not disable VPN synchronization.
        log.warning("node_metrics_interface_invalid")
        return MetricsCollector(disk_path)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    control = ControlClient(
        os.environ["CONTROL_URL"], UUID(os.environ["NODE_ID"]), os.environ["NODE_TOKEN"],
    )
    state = NodeState(Path(os.environ["NODE_STATE_PATH"]))
    backend = XrayBackend(
        os.environ["XRAY_BINARY"], int(os.environ["XRAY_API_PORT"]),
        os.environ["XRAY_INBOUND_TAG"],
    )
    collector = configure_collector(
        Path(os.environ["NODE_STATE_PATH"]).parent,
        os.environ.get("NODE_METRICS_ENABLED") == "1",
        os.environ.get("NODE_METRICS_INTERFACE") or None,
    )
    interval = int(os.environ.get("NODE_POLL_SECONDS", "15"))
    if not 1 <= interval <= 3600:
        raise ValueError("Invalid polling interval")
    try:
        while True:
            cycle(control, state, backend, collector)
            time.sleep(interval)
    finally:
        control.client.close()


if __name__ == "__main__":
    main()
