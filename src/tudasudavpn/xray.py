"""Local Xray CLI adapter. Never expose the unauthenticated Xray API remotely."""

import json
import re
import subprocess
from dataclasses import dataclass
from uuid import UUID

from tudasudavpn.vpn import Credential, NodeError, is_managed


@dataclass(frozen=True)
class XrayBackend:
    binary: str
    port: int
    inbound_tag: str
    timeout: int = 5

    def __post_init__(self) -> None:
        if not 1 <= self.port <= 65535 or not 1 <= self.timeout <= 60:
            raise ValueError("Invalid local API port or timeout")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.inbound_tag):
            raise ValueError("Invalid inbound tag")

    def _run(self, command: str, *args: str, data: str | None = None) -> str:
        try:
            result = subprocess.run(
                [self.binary, "api", command, f"--server=127.0.0.1:{self.port}",
                 f"--timeout={self.timeout}", *args],
                input=data, capture_output=True, text=True, timeout=self.timeout + 2,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            # CLI output may contain credentials, never attach it to logs or exceptions.
            raise NodeError("Xray API command failed") from None
        return result.stdout

    def list_users(self) -> dict[str, UUID]:
        raw = self._run("inbounduser", f"-tag={self.inbound_tag}")
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict) or set(payload) - {"users"}:
                raise ValueError
            result = {}
            for user in payload.get("users", []):
                email = user["email"]
                account = user["account"]
                if account["_TypedMessage_"] != "xray.proxy.vless.Account":
                    raise ValueError
                if not isinstance(email, str) or email in result:
                    raise ValueError
                if account.get("flow", "") != "xtls-rprx-vision":
                    raise ValueError
                result[email] = UUID(account["id"])
            return result
        except (ValueError, KeyError, TypeError, AttributeError):
            raise NodeError("Unexpected Xray user response") from None

    def add(self, credential: Credential) -> None:
        payload = {"inbounds": [{
            "tag": self.inbound_tag,
            "port": 1,
            "protocol": "vless",
            "settings": {"decryption": "none", "clients": [{
                "id": str(credential.secret), "email": credential.email,
                "flow": "xtls-rprx-vision",
            }]},
        }]}
        self._run("adu", "stdin:", data=json.dumps(payload))
        if self.list_users().get(credential.email) != credential.secret:
            raise NodeError("Xray did not confirm user creation")

    def remove(self, email: str) -> None:
        if not is_managed(email):
            raise NodeError("Refusing to remove unmanaged user")
        self._run("rmu", f"-tag={self.inbound_tag}", email)
        if email in self.list_users():
            raise NodeError("Xray did not confirm user removal")
