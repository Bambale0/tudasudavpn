# Real Xray lifecycle integration

CI downloads the official XTLS/Xray-core Linux amd64 release v26.11.9 and checks
the SHA-256 digest published in GitHub release metadata before executing it.
Release: https://github.com/XTLS/Xray-core/releases/tag/v26.11.9

The smoke test launches real Xray server and client processes on loopback,
generates temporary credentials and a TLS certificate (verified by the client),
and sends a request to an isolated local HTTP origin through the actual VLESS
Vision data path. No external traffic or production credentials are used.

Checks: empty inbound rejects an unknown UUID; grant permits a request;
reconciliation is idempotent; a real process restart loses runtime users and the
durable state restores them; revocation blocks new connections; expiration
removes access at the exact boundary during a reconciliation tick.

Run locally with a verified binary:
```sh
XRAY_TEST_BINARY=/absolute/path/to/xray pytest -q tests/test_xray_live.py
```
Requires openssl and a local loopback network. Missing binary is a failure in CI.

Scope: this uses TLS/VLESS Vision, not REALITY. A separate REALITY-specific
staging connectivity test remains mandatory before enabling sales. Revocation
of already-open streams, device clients, and host-level clock and restart
policies remain unverified. No deployment is performed.

## Loopback isolation
Xray v26.11.9's Freedom outbound defaults to blocking private destinations for
VLESS. See https://github.com/XTLS/Xray-core/blob/v26.11.9/proxy/freedom/freedom.go .
The test fixture permits only its ephemeral loopback HTTP origin port and blocks
all other TCP/UDP destinations. This exception is not a production setting.
