# tuda suda VPN

Independent Telegram VPN service backed by PostgreSQL.

## Run locally

Requires Python 3.12+ and PostgreSQL. Create a virtual environment and install:

```sh
python -m venv .venv
# Activate the virtual environment for your OS.
pip install -e '.[dev]'
cp .env.example .env
```

Set `BOT_TOKEN`, `ADMIN_IDS` (comma-separated Telegram user IDs), and `DATABASE_URL`
(`postgresql+psycopg://...`) in the local environment or ignored `.env` file.
Export `DATABASE_URL` in the shell for Alembic, then run:

```sh
alembic upgrade head
python -m tudasudavpn.bot
```

## Telegram menus

- `/start` registers the Telegram ID once and opens the private menu with tariffs,
  subscription status, connection instructions, and support.
- `/admin` opens a private menu for IDs in `ADMIN_IDS`. It shows registered user,
  published tariff, and active subscription counts, plus the full tariff catalog.
  Every admin button checks the allowlist again.

The database starts with an empty catalog. In /admin, open tariff management.
Create a hidden tariff using the displayed /plan_create command; open its card
to edit name, duration and Stars price using /plan_edit with the current revision.
Publish or hide from the card with confirmation. Hiding preserves existing
subscriptions and historical data. Duplicate creation updates and stale edits
cannot create duplicate tariffs or overwrite a newer revision; changes are audited.
The catalog is informational: payment and automatic provisioning remain disabled.
Store the support contact in bot_settings with the key support_contact.

The subscription menu reads the current `vpn_subscriptions` row for the caller.
It shows the saved plan name and expiry. To enable config and QR delivery for
an existing VPN entitlement, the provisioning system must supply an unexpired,
unrevoked row and encrypt its single VLESS URI with Fernet before saving it in
`encrypted_config`. The URI must contain only printable ASCII without spaces
and be at most 1024 bytes. Supply the matching, dedicated Fernet key through
`VPN_CONFIG_KEY` in the bot's secret environment. The bot checks the entitlement
again on every download or QR request.

## Checks

```sh
ruff check .
pytest -q
```

Set `TEST_DATABASE_URL` to a disposable migrated PostgreSQL database to include
integration tests. See [roadmap](docs/ROADMAP.md).

See [Lava.top](docs/LAVA_TOP.md) for the new independent web checkout and
[legacy YooKassa reconciliation](docs/PAYMENTS.md) for historical payments.

See [test fulfillment](docs/FULFILLMENT.md) for the paid-order worker and node ACK gate.

See [customer administration](docs/CUSTOMERS.md) for user search, orders and access revocation.

See [broadcasts](docs/BROADCASTS.md) for opt-in campaigns and delivery controls.

See [referral program](docs/REFERRALS.md) for controlled invitation bonuses.

See [guided administration](docs/GUIDED_ADMIN.md) for button-driven tariff,
customer search and broadcast workflows. Legacy commands remain supported.

Device connection guides (including routers) are listed in [device guides](docs/DEVICES.md).

Release readiness and evidence requirements: [release gates](docs/RELEASE_GATES.md).
