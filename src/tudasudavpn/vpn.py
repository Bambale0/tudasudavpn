"""Desired-state reconciliation for an exclusive, managed VPN inbound."""

from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True)
class Credential:
    key_id: UUID
    secret: UUID = field(repr=False)
    expires_at: int

    def __post_init__(self) -> None:
        if type(self.expires_at) is not int or not 1 <= self.expires_at <= 253402300799:
            raise ValueError("Invalid credential expiration (UTC Unix seconds)")

    @property
    def email(self) -> str:
        return f"tsvpn-{self.key_id.hex}@managed.invalid"


class NodeError(RuntimeError):
    """Node operation or observation failed; do not mark provisioning complete."""


class NodeBackend(Protocol):
    def list_users(self) -> dict[str, UUID]: ...
    def add(self, credential: Credential) -> None: ...
    def remove(self, email: str) -> None: ...


def reconcile(backend: NodeBackend, desired: tuple[Credential, ...]) -> None:
    """Single-writer operation. Re-read state on every attempt, including after failure."""
    target = {c.email: c for c in desired}
    if len(target) != len(desired) or len({c.secret for c in desired}) != len(desired):
        raise ValueError("Duplicate desired key or credential")
    current = backend.list_users()
    # The configured inbound must be dedicated to this service. Never remove unknown users.
    if any(not is_managed(email) for email in current):
        raise NodeError("Unmanaged user detected in dedicated inbound")
    for email, secret in current.items():
        if email not in target or target[email].secret != secret:
            backend.remove(email)
    current = backend.list_users()
    for email, credential in target.items():
        if email not in current:
            backend.add(credential)
    expected = {email: c.secret for email, c in target.items()}
    if backend.list_users() != expected:
        raise NodeError("Node state does not match desired state")


def is_managed(email: str) -> bool:
    if not email.startswith("tsvpn-") or not email.endswith("@managed.invalid"):
        return False
    value = email.removeprefix("tsvpn-").removesuffix("@managed.invalid")
    try:
        return UUID(hex=value).hex == value
    except ValueError:
        return False
