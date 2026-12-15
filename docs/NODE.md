# Node lifecycle implementation (VPN-02, part 1)

The first node layer reconciles desired credentials against one dedicated VLESS inbound using the local Xray CLI backed by HandlerService. Source contract: https://github.com/XTLS/Xray-core/tree/main/main/commands/all/api . Xray must be installed and its API confined to loopback; the configured inbound must be exclusively managed by this application. No public control endpoint is introduced.

- vpn.py: backend interface and verified reconciliation; no deletion of unmanaged accounts.
- xray.py: local CLI adapter, bounded command timeouts, JSON validation and postcondition verification. CLI failures may return zero, hence the independent readback.
- node_state.py: persistent node-local desired snapshots, monotonic revisions, conflicting revision rejection, idempotent retry after ambiguous results, restore after Xray restarts. SQLite is only the node cache, not the commercial system of record.

The state DB contains credentials: place it in an agent-owned directory with mode 0700, DB mode 0600, and exclude it from logs and unencrypted backups. Single agent process and no other writers to the inbound. Persist a desired snapshot before applying; retry apply after interruption. A missing initial snapshot is not an empty desired state.

Remaining before VPN-02 acceptance: pin and exercise an actual Xray release with an isolated dedicated inbound; authenticated central control channel and scheduler, node registration/health, authoritative PostgreSQL state, end-to-end provisioning, revocation and connection smoke. Removal of an account must not be marketed as immediate termination of existing sessions without verification. The bot remains disabled for sales. No node is deployed by this PR.
