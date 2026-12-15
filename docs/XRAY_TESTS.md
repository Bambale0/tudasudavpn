# Real Xray lifecycle integration

CI downloads the official XTLS/Xray-core Linux amd64 release v26.11.9 and checks
the SHA-256 digest published in GitHub release metadata before executing it.
Release: https://github.com/XTLS/Xray-core/releases/tag/v26.11.9

The parameterized smoke test launches real Xray server and client processes on
loopback and exercises both TLS/VLESS Vision and REALITY/VLESS Vision. It generates
ephemeral client UUIDs, a TLS certificate and (for REALITY) an X25519 key pair.
The REALITY target is an isolated threaded local TLS 1.3 server with ALPN, not a
public website. The request travels to a separate local HTTP origin through the
actual VLESS data path. No external traffic or production credentials are used.

Checks: empty inbound rejects an unknown UUID; grant permits a request;
reconciliation is idempotent; a real process restart loses runtime users and the
durable state restores them; a replacement UUID denies the old client and
allows the new client; revocation blocks new connections; expiration removes
access at the exact boundary during a reconciliation tick.

Run locally with a verified binary:
```sh
XRAY_TEST_BINARY=/absolute/path/to/xray pytest -q tests/test_xray_live.py
```
Requires openssl and a local loopback network. Missing binary is a failure in CI.

Scope: both transports are tested against the pinned Xray binary on loopback.
An external REALITY-specific staging test still remains mandatory before sales;
the loopback test does not establish real-world reachability, DNS/IPv6 behavior,
router/client compatibility or revocation of already-open streams. No
deployment is performed.

REALITY schema reference: https://xtls.github.io/en/config/transports/reality.html
The target accepts concurrent TLS connections so background probes cannot
serialize the restart scenario.
Local target ALPN rationale: https://github.com/XTLS/Xray-core/issues/7243

## Loopback isolation
Xray v26.11.9's Freedom outbound defaults to blocking private destinations for
VLESS. See https://github.com/XTLS/Xray-core/blob/v26.11.9/proxy/freedom/freedom.go .
The test fixture permits only its ephemeral loopback HTTP origin port and blocks
all other TCP/UDP destinations. This exception is not a production setting.
