# Project instructions

Follow https://github.com/Bambale0/.agents/blob/main/AGENTS.md and discover relevant skills before changes. Read README and docs/ROADMAP.md. Use focused PRs and tests; never deploy or enable sales without verified end-to-end flows.

- All admin actions must enforce Telegram user ID allowlist from ADMIN_IDS and private-chat context, including callbacks and FSM transitions.
- Never commit secrets, live VPN credentials, subscription URLs, user data or node addresses.
- Business settings belong in the database; no fixed prices or quotas in handlers.
- Payments and provisioning require transactional idempotency, durable retries, reconciliation and audit events.
- Do not claim features complete without tests and appropriate smoke checks.
- Do not use shared infrastructure or modify other projects without explicit scope.
