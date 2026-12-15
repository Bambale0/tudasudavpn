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
license to grant new credentials. No automatic expiry is implemented yet; offline
revocation is delayed. Do not enable commercial subscriptions until expiry handling,
token rotation/revocation, admin registration, subscription lifecycle and real Xray
integration tests are complete. No production host or secret is configured.

The node uses bearer auth over verified TLS (not mutual TLS). mTLS can be added at
deployment. Operational provisioning and secret rotation require a dedicated runbook.
