# Paid order fulfillment (isolated test environment)

No live sales are enabled. Use a disposable staging PostgreSQL database,
separate test shop, explicit test node and dedicated encryption keys. The node
must be registered with ControlStore.register(test_fulfillment=True) by trusted
operator code; never enable this flag for a production node.

The worker processes an existing verified paid order, rechecks payment through
YooKassa, locks the order and user, and atomically publishes the new credential
snapshot and records the target node revision and expiry. It does not expose
a subscription yet. Existing managed renewals keep the same UUID and add
days to the later of current time or previous expiry. Concurrent orders for the
same user serialize; subsequent orders wait until the first is finalized.
On a later tick it re-verifies payment and waits for a fresh acknowledgment of
the latest desired node revision, checks that the target credential remains
present and matches its encrypted configuration and expiry, then commits the
subscription and marks the outbox processed in the same transaction. The
existing Telegram subscription menu exposes its protected config and QR. It
also indicates paid orders still pending. No unsolicited messages are sent.

Run the worker with python -m tudasudavpn.fulfillment. The default is disabled.
Required environment: DATABASE_URL, YooKassa test credentials and
YOOKASSA_TEST_ENABLED=1, VPN_TEST_FULFILLMENT_ENABLED=1, VPN_TEST_NODE_ID,
CONTROL_ENCRYPTION_KEY and VPN_CONFIG_KEY, VPN_TEST_CONFIG_TEMPLATE (a trusted
node-specific VLESS URI template with exactly one {uuid} in the user field).
The bot and worker share VPN_CONFIG_KEY; node API and worker share
CONTROL_ENCRYPTION_KEY. Do not log or commit actual templates or credentials.
Set VPN_NODE_FRESHNESS_SECONDS and FULFILLMENT_POLL_SECONDS if required.

Recovery: the pending target and expiry are stored before acknowledgement.
A restart or duplicate worker cannot extend the same order twice. Expiration
starts at the provisioning attempt, not at ACK; if ACK is delayed beyond expiry,
the job needs review instead of silently consuming payment. Jobs with
review_reason require operator intervention. Existing unmanaged or revoked
subscriptions are never overwritten by the worker. A missing/modified assigned
key also requires review. No automatic refund, dispute reconciliation, manual
review UI or live node enrollment is introduced here.
Verified refunds stop pending fulfillment. A full refund of the current
traceable purchase removes its issued or prepared credential, or restores the
previous expiry when the purchase was a renewal. The desired VPN state and the
subscription are updated in one database transaction. A partial refund during
preparation rolls back the prepared grant and remains in operator review. A
partial refund after activation and any older or conflicting refund require
operator review to preserve newer access. Jobs created before the refund
migration lack the previous access snapshot and also require review. The Telegram
admin card shows the refunded amount, whether review is needed and when the
node still needs to acknowledge the updated desired state.

ACK is evidence of the node's last confirmed reconciliation, not proof of
current client connectivity or immediate termination of existing sessions.
REALITY and a real Telegram test-shop flow still need dedicated smoke testing.

See [NODES.md](NODES.md) for staging node pools, capacity and maintenance admission.

For manual grants in an isolated test environment, set VPN_TEST_MANUAL_ONLY=1
alongside VPN_TEST_FULFILLMENT_ENABLED=1 and configure the test node, database
and encryption keys. The fulfillment process handles only confirmed manual grants
and previously verified refunds in this mode. It leaves paid orders queued and
starts without a YooKassa client or credentials.
