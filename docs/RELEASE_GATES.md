# Release gates

Technical release and commercial activation are separate. No live payment
credentials, provider traffic or sales activation are part of CI. Do not
change shared or unidentified hosts. A green run is necessary but does not
prove the deployed Telegram bot, Xray REALITY or physical device flows.

## Automated release evidence

- Ruff, complete pytest suite, PostgreSQL migration from an empty DB and
  Alembic metadata consistency.
- A separate synthetic PostgreSQL database at revision 0018 is seeded with
  representative historical accounts, payment/fulfillment/refund records and
  administrative revoke history, dumped, SHA-256 verified, restored into a
  separate database, migrated to head and checked. Confirm the original DB
  stays at revision 0018. This does not substitute for the actual staging copy.
- A bounded synthetic contention test runs 64 paid requests over eight
  workers against a 32-key node capacity, then concurrently finalizes and
  replays the admitted requests. Assert exactly 32 unique keys, assignments,
  subscriptions and completed jobs. The CI log measures preparation and
  finalization time on the runner; this is neither VPN bandwidth nor a
  production SLA.
- Pinned Xray artifact integrity, real TLS and REALITY loopback lifecycle tests,
  including key replacement. External client and host checks remain mandatory.
- Regression tests for tenant/administrator isolation, webhook verification,
  duplicate jobs, stale callbacks, revoke fences and safe manual regrant.

## Staging gate (operator records evidence, not merely a checkmark)

1. Identify the authorized staging host and its current release SHA, DB
   revision, services, configuration permissions and payment-disabled state.
2. Take a verified encrypted/protected DB archive and configuration backup;
   restore the archive into a separate scratch DB, migrate it to the exact
   candidate SHA and run the test suite there. Verify original entitlements,
   ledger totals, node mappings and audit records. Never use live credentials
   in tests; do not let the scratch database connect to real services.
3. Stop all staging writers before schema migration, preserving the Xray
   data plane and local node state. Verify process versions, migrate once,
   start matching new control API/worker/bot/agent code with payment disabled.
4. Verify health, service journals, desired/applied revisions, freshness,
   metrics, backup and restore, and that no live-payment workers were started.
5. On isolated test accounts, manually grant, connect using REALITY, renew,
   reissue, check that the previous key cannot make new connections, revoke,
   wait for ACK and check new connections fail. Repeat explicit manual
   regrant. Check device guides and navigation with a real Telegram client.
   Use actual representative iOS/Android/desktop and compatible routers;
   document DNS/IPv6 behavior, restart and reconnect.
6. If any gate fails, stop new writes, preserve logs and the current data,
   return to the last verified compatible release. Migration 0027 is
   and migration 0030 are intentionally not downgradeable; restore a backup only if no intervening
   business records would be lost, otherwise reconcile/fix forward.
7. Document measured limits, on-call ownership, alerting, off-host backups
   and remaining known issues. No commercial launch while any P0 gate fails.

## Commercial activation (separately authorized)

A real authorized Lava.top merchant with a dynamic-price RUB offer and public
HTTPS return/OAuth origin, live payment and polling/reconciliation smoke,
receipt/fiscalization and policy review, manual refund/dispute reconciliation
and referral clawback procedure, and protected production configuration
remain gates. Do not remove historical YooKassa records or credentials needed
for unresolved orders. Live activation requires the approved node pool and
cutover procedure in LAVA_TOP.md, plus the legacy scope rules in PAYMENTS.md. In-Telegram digital
sales must follow the Telegram Stars requirement. No live sales before approval.

Operators can inspect **На проверке** in the private admin menu: unresolved
payment/refund, grant, trial and key reissue records, with correlation IDs and
customer navigation. The queue is read-only and intentionally does not retry,
refund, dismiss or modify financial state. Reconciliation remains an explicit
operator procedure; no raw provider response, checkout URL or key is shown.

The private admin **Очереди и задержки** screen and the read-only CLI
`python -m tudasudavpn.operations` (DATABASE_URL from the protected service
environment) provide the same aggregate snapshot. Nine fixed queue categories
report unresolved rows, due attempts, prepared/sending rows and oldest age.
Refund age starts at the latest observed refund amount, and a published refund
node revision is reported separately until acknowledged. Counts are database
state, not worker heartbeats: a due row may be delayed by provider backoff,
capacity, a disabled worker or an unavailable node. The broadcast count is
recipients in queued campaigns; it excludes draft and terminal campaigns.
No automatic resends, retry or alert thresholds are enabled. Operators should
compare queue age over time with service journals and node health, and use
**На проверке** for explicit review records. Periodic historical payment
reconciliation and future notification events are not included. No raw
customer, credential, message, or payment payload appears in the CLI output.
