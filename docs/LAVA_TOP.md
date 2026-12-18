# Lava.top — polling-only payment provider

Official API: https://developers.lava.top/ru and https://gate.lava.top/docs.

Lava is disabled by default. On cutover Lava is the sole provider for new sales;
YooKassa remains available for legacy reconciliation only. Orders are
owned by an explicit provider, merchant scope and TEST/LIVE mode. Both enabled
providers use one PostgreSQL payment ledger, outbox, referral and node ACK
pipeline. Lava one-time invoices are LIVE only.

## Configuration

Set these values in the protected payment environment shared by the bot,
payment worker and fulfillment service:

```dotenv
PAYMENT_NEW_PROVIDER=lava_top
YOOKASSA_MODE=live
LAVA_LIVE_ENABLED=0
BOT_LAVA_LIVE=0
BOT_YOOKASSA_LIVE=0
BOT_YOOKASSA_TEST=0
LAVA_MERCHANT_ID=
LAVA_OFFER_ID=
LAVA_API_KEY=
```

Set LAVA_LIVE_ENABLED=1 only on the accepted live stack. The independent
HTTPS storefront selects Lava, asks for the email, and offers an authenticated,
CSRF-protected manual check. It rejects old purchase intents from YooKassa.
Keep YOOKASSA_LIVE_ENABLED and live credentials only if needed for historical
live orders; these do not enable new YooKassa checkout. Old test orders must
be reconciled separately using their original credentials before the mode
switch. Use BOT_LAVA_LIVE only in a channel where external RUB checkout is
permitted; do not activate non-Stars digital checkout inside Telegram.

Choose a stable merchant identifier (it is a local account namespace, not an
API key). Do not change it during credential rotation. Keep the approved
dynamic-price one-time offer UUID in LAVA_OFFER_ID. Create the API key in
Lava's author cabinet. Never commit the credentials. Verify the merchant
accepts VPN sales and the integration complies with Telegram's digital
services rules; an external independent storefront is the compliant route.

## RUB payment methods

For a one-time RUB purchase, the customer selects a bank card or SBP before
checkout. The order stores the selected method immutably. The v3 invoice
request uses SMART_GLOCAL/CARD or PAY2ME/SBP as documented. Replayed requests
must use the same selection; no second invoice is created and there is no
fallback between routes. Older orders without a selection keep the documented
card default; their existing invoice is never modified. The monthly
subscription adapter is separate and does not offer SBP.

## Monthly offer catalog (preparation only)

Bind the complete monthly catalog using local tariff IDs and Lava offer UUIDs
in the protected payment environment:

```bash
python -m tudasudavpn.lava_recurring PLAN_ID=OFFER_UUID [PLAN_ID=OFFER_UUID ...]
```

This verifies each published 30-day tariff against a subscription offer's
fixed monthly RUB price with an authenticated API GET, then atomically stores
the mapping in `bot_settings.lava_monthly_offers` with the tariff revision and
amount. A failed verification leaves the previous catalog intact. A changed
tariff revision or provider price invalidates the binding; reverify after a
plan edit. Names are not used to select the offer. The command creates no
invoice and cannot start recurring payments. It does not activate the
subscription adapter in the bot or worker. Before enabling automatic
renewals, implement durable consent, one active contract per customer,
independent verification and ledger entries for renewal invoices, calendar
period fulfillment, owner-bound cancellation and real end-to-end testing.

## Reconciliation: no webhook

The customer selects a published tariff and supplies their email, which is
sent directly to Lava to create the invoice. The local quote is immutable;
the API receives the exact amount in RUB from the database, not the client.
Buyer email is stored separately from the payment ledger in encrypted form,
bound to the Telegram user ID, when an authorized invoice creation is claimed.
Configure a dedicated Fernet key in `LAVA_EMAIL_ENCRYPTION_KEY` in the protected
shared payment environment; keep a protected backup of the key and never log
or commit it. The bot offers reuse or entry of another email, and the authenticated
storefront pre-fills the saved address. Without the key storage is disabled,
but existing checkout remains available. In Telegram, a plain email
message may resume a single unambiguous owned bot order from the last 30 minutes.
If several recent orders exist, reply to the specific bot request instead.
A repeat email never creates another order or bypasses the durable invoice claim.

- A durable unique order claim is committed before the single POST
  /api/v3/invoice. The POST response never marks the order paid.
- Poll GET /api/v2/invoices/{id} starting 15 seconds after the invoice
  creation response, then at 15-second intervals, for at most 5 minutes.
  A short internal database scheduler tick avoids adding a second polling
  interval. Provider timeouts, worker load and outages can delay a check;
  new automatic invoice checks do not start after the five-minute deadline.
- Verify invoice identity, one-time contract type, order correlation in
  clientUtm, COMPLETED status, RUB currency and exact receipt amount.
  A return URL or successful create response never grants access.
- If creation is ambiguous, recover the original invoice through the
  authenticated invoice history API. Require a unique exact order
  correlation; never replay POST after a timeout or crash.
- After 5 minutes, an unresolved order moves to review. The customer may
  use the owner-bound, rate-limited "Проверить оплату" button to reconcile
  delayed payment through the API. No new invoice is created. Do not
  cancel or grant access merely because a local timer expired.
- Payment confirmation writes the existing transactional outbox; fulfillment
  independently verifies payment before key preparation and ACK finalization.
  All post-payment checks are independent of the pending invoice polling window.

No incoming webhook, webhook secret or new public webhook endpoint is required.

## Operational gates

The documented invoice GET response does not provide authoritative cumulative
refund/chargeback totals. In API-only mode, refunds and disputes require
merchant/operator reconciliation; do not infer them from an invoice status or
fabricate amounts. Confirm the operational refund procedure before enabling
sales. A real merchant checkout, exact returned schema, paid invoice, late
payment, canceled invoice, VPN node ACK and device access smoke remain required.

Leave LAVA_LIVE_ENABLED and BOT_LAVA_LIVE off until production acceptance.
Switch only after a protected configuration backup, DB restore/migration test,
and exact-SHA deploy are approved. Do not remove historical YooKassa data.
The regression tests use synthetic API responses, not real provider payments.

## Restricted payment smoke tariff

Migration 0033 creates one 100 RUB, one-day tariff that is visible only to
ADMIN_IDS in Telegram and to authenticated ADMIN_IDS on the independent
Lava storefront. Do not publish it to ordinary customers.
For a closed smoke, use LAVA_ADMIN_SMOKE_ONLY=1 on the independent storefront
with ADMIN_IDS set; ordinary purchase intents fail closed. For an authorized
bot test channel, BOT_LAVA_ADMIN_SMOKE=1 permits checkout only for the restricted tariff.
Published RUB tariffs always have a purchase button in the Telegram catalog;
when checkout is disabled, clicking it explains that payment is unavailable.
Only ADMIN_IDS see the restricted tariff in their normal catalog or admin card.
BOT_LAVA_LIVE=0 still keeps public bot checkout off. Both order creation and invoice creation
recheck server-side administrator access; forged callbacks do not grant it.
No invoice or real payment is created by the migration. The tariff may be
hidden or its price edited using the existing audited admin actions.
