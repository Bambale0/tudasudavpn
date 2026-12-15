# VPN node administration (staging)

In /admin choose VPN-серверы, select a node. Status describes authenticated
control-plane contact and desired/applied revision; it does not prove client
connectivity. Assigned accounts include expired allocations. Active keys are
unexpired entries in the desired snapshot, not connected sessions. Unknown
snapshot counts are shown as unavailable. The node card also displays the latest authenticated resource sample when
telemetry is enabled. Client connectivity and latency are not inferred from it.

Use /node_edit ID REV CAPACITY | LABEL to set a display name and capacity.
Capacity is the number of unexpired desired credentials, including prepared
orders. Use '-' to clear the limit. Maintenance and capacity restrict new or
reactivated credentials, not active renewals or finalization of prepared jobs.
Reducing capacity does not evict customers. Settings updates are audited and
optimistically versioned. Maintenance toggles require a second click.

Configure VPN_TEST_NODES_JSON in the protected worker environment as a JSON
object mapping registered test node UUIDs to node-specific VLESS templates.
Existing single-node environment variables remain supported. The worker
serializes admissions using database node row locks in UUID order, selects
the least occupied eligible test node, and preserves existing assignments.
If no node is available the durable job waits; it is not falsely marked paid
or provisioned. Registration and token delivery remain an operator operation
via ControlStore; no node credentials are sent through Telegram. The test
node pool is explicitly configured, not implicitly all registered hosts.
No live node bootstrap or real-world traffic tests are performed.

## Node telemetry

Deploy the central migration/API first, then set NODE_METRICS_ENABLED=1 in the
agent environment. Set NODE_METRICS_INTERFACE to the actual dedicated Linux
network interface if traffic counters are wanted. No interface is guessed.
The agent reads /proc/stat and /proc/meminfo, the filesystem containing its
state file, and the selected interface in /proc/net/dev. CPU and rates are
computed between samples (first sample, reset or unavailable counters show
unknown). RAM usage is total minus MemAvailable; disk usage is total minus
reported free space. Network totals include all traffic on that interface,
not per-user or VPN-only traffic. They reset with interface/host resets.

The API uses existing node bearer authentication. It stores only the most
recent bounded sample with server receipt time, does not update ACK or
last_seen, and clears samples on token rotation/revocation. The admin card
shows stale/missing metrics without treating them as zero; the freshness
threshold is the existing VPN_NODE_FRESHNESS_SECONDS setting. An unavailable
metrics endpoint or collector does not prevent subsequent reconciliation.
The separate report uses a three-second timeout. Protect it behind the same
TLS, body-size and rate limits as the control API. No traffic contents,
client addresses or credentials are collected. No persistent history,
connected-session counts, user traffic attribution, external latency probe
or paging rules are implemented. Verify with a real staging sample before
production activation.

An invalid optional interface configuration is logged and disables only
network counters, not the agent or remaining resource metrics.
