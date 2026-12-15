# VPN node administration (staging)

In /admin choose VPN-серверы, select a node. Status describes authenticated
control-plane contact and desired/applied revision; it does not prove client
connectivity. Assigned accounts include expired allocations. Active keys are
unexpired entries in the desired snapshot, not connected sessions. Unknown
snapshot counts are shown as unavailable. CPU, RAM, traffic and latency are
not measured by this release.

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
