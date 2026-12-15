# Central node control (VPN-02, part 2)

The central service holds per-node revisioned encrypted desired snapshots in PostgreSQL.
Registration creates a random UUID and a 256-bit bearer token; only its SHA-256 digest is
stored. The token must be delivered to the node by an authorized secret delivery process.
There is no public registration or publishing endpoint. Internal ControlStore methods
are the integration boundary for the future subscription and admin services.

Apply migrations with alembic upgrade head (DATABASE_URL must use postgresql+psycopg).
Set CONTROL_ENCRYPTION_KEY to a Fernet key generated securely outside Git; protect and
back up the key separately. Serve with uvicorn tudasudavpn.control_api:app_factory
--factory behind authenticated TLS transport (HTTPS with certificate validation).
Disable access/body logging for credential endpoints; no caching. Put rate limiting
and network restrictions at the reverse proxy. Use least privilege for the database.

Node environment: CONTROL_URL (HTTPS origin), NODE_ID, NODE_TOKEN, NODE_STATE_PATH,
XRAY_BINARY, XRAY_API_PORT, XRAY_INBOUND_TAG, NODE_POLL_SECONDS (optional, defaults 15).
Run python -m tudasudavpn.node_agent as a dedicated service account. Use a single
process, a dedicated inbound and an agent-owned directory. Xray API stays local.
Publish revisions using optimistic compare-and-swap; acknowledgment is only sent after
local verified application. Transport failure retries the cached state; it is not a
license to grant new credentials. Every credential now has a mandatory UTC Unix
expiration; the node filters expired credentials at every application, including
HTTP/transport failures, and persists the maximum observed clock value. Requires
a correctly synchronized host clock and a running agent. Revocation before expiry
while offline is still delayed. Rotation/revocation of node bearer tokens is
available internally, not yet in Telegram admin. It changes control-plane access,
not the VPN sessions. Do not enable commercial subscriptions until real Xray and
subscription lifecycle integration tests are complete. No host is configured.

The node uses bearer auth over verified TLS (not mutual TLS). mTLS can be added at
deployment. Operational provisioning and secret rotation require a dedicated runbook.

## Upgrade note
This is a pre-release protocol change. Earlier snapshots have no expiry and are
not compatible with the new mandatory expiry contract. Before any rollout with
existing data, explicitly reconstruct snapshots from trusted subscription records;
never infer expiration or discard node state. There is no live deployment assumed.

ACK confirms reconciliation of the effective (unexpired) credentials at the time
of application, not proof that each credential in that revision is still active.
Expiration is checked on synchronization ticks, not per network packet. Existing
sessions, timing bounds and recovery after agent failure need live tests.
