# Product scope and acceptance

Telegram-only customer UI and full administrator UI. Initial architecture: Python 3.12, aiogram, PostgreSQL, SQLAlchemy/Alembic, durable workers, isolated VPN-node management adapter for Xray-core/VLESS REALITY. FastAPI/Redis may be introduced where needed. No Mini App required.

| Epic | Scope / acceptance |
|---|---|
| VPN-01 | Scaffold, config validation, private admin auth, test infrastructure. |
| VPN-02 | Node registration, authenticated control channel, provisioning/revocation, health checks, reconciliation after restarts, actual connectivity test. |
| VPN-03 | Start, catalog, subscription details, device instructions, support, QR/config retrieval. No inaccessible buttons. |
| VPN-04 | Configurable plans and periods, immutable order snapshots, Lava.top RUB web payments, legacy YooKassa reconciliation, Stars only for in-Telegram purchases, refunds, unique payment IDs, transactional outbox, retries, expiry and renewal. No activation before payment verification. |
| VPN-05 | Admin search and paginated user cards, grant/revoke/extend subscriptions, keys, blocked users, audited actions with confirmation. |
| VPN-06 | Node lifecycle, capacity, maintenance mode, assignments, health and metrics. Initial host bootstrap remains an infrastructure operation. |
| VPN-07 | Broadcast draft, preview, segment selection, confirmation, progress, cancellation, rate limits and retries; configurable notifications. |
| VPN-08 | Promo and referral rules, transactional redemption, anti-abuse limits, no self-referrals. |
| VPN-09 | Real statistics, revenue, refunds, retention, conversion, expenses and CSV exports; separate currencies. |
| VPN-10 | Support tickets and replies, configurable texts, FAQ, welcome media, button labels and visibility. |
| VPN-11 | Security review, migration and restore tests, concurrency tests, telemetry, end-to-end checks for all buttons. |
| VPN-12 | Authorized staging/production deployment, real device and payment smoke tests, rollback runbook. |

## Invariants

- Admin IDs come only from environment; each privileged message, callback and state transition validates the actor and private chat.
- No hardcoded commercial prices, terms, countries or server addresses. Values on supplied mockups are illustrative.
- Telegram digital service sales use Stars (XTR): https://core.telegram.org/bots/payments-stars .
- PostgreSQL is authoritative for orders, subscriptions, entitlements and audit. A verified payment is durable even if provisioning is temporarily unavailable.
- The VPN data plane remains available when the bot is down. Reconciliation must recover desired user state after restart.
- Do not store traffic contents in application logs; redact secrets, keys and subscription links.
- A public repository must not contain real tokens, endpoints, credentials or customer data.
- Real device limits and bandwidth constraints need validated infrastructure enforcement before advertising them.
- No sales or production readiness claims until actual provisioning, revocation, billing and device flows pass.

## Open deployment inputs

Bot token and administrator Telegram IDs (secure environment only), approved VPN nodes, subscription endpoint domain, commercial tariff rules, support contact and policy text. Do not invent values or deploy to unrelated systems.
