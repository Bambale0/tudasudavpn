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
plan edit. Names are not used to select the offer. The command creates no invoice and cannot start recurring payments.

## Monthly subscription lifecycle

The recurring catalog is separate from one-time CARD/SBP checkout.
`LAVA_RECURRING_ENABLED=0` (default) disables **new** monthly purchases.
`LAVA_RECURRING_ADMIN_ONLY=1` (default) restricts monthly purchases to
`ADMIN_IDS` when the feature is enabled. Both ordinary RUB routes are unchanged.
The dedicated email encryption key must be configured before opening recurring sales.
Existing contracts remain reconcilable and cancellable when new sales are disabled.

The bot displays the monthly price, billing interval and cancellation terms,
and requires the customer to explicitly select and confirm monthly card
billing before opening Lava. The authenticated web storefront similarly
requires a monthly consent checkbox. Monthly offers are fixed-price; SBP
and promo codes remain one-time only. Lava manages debits; this application
never charges a card directly, retries a lost POST, or converts an existing
one-time customer to auto-renewal.

Migration 0036 records the immutable offer, parent order and verified paid
period, plus an encrypted original checkout email and consent timestamp.
A unique open contract per customer prevents multiple subscriptions from
duplicate or different checkout intents. A contract remains open pending
verification of cancellation, including when a checkout response is lost.
The original email is used for cancellation even if the customer edits
their saved email later.

Initial invoices are checked every 15 seconds for up to five minutes, as in
one-time checkout. In addition, the recurring worker discovers known
contracts via the authenticated subscription endpoint every five minutes.
A late completed first invoice or renewal must be checked via its individual
invoice endpoint, with exact amount, currency, type, parent identity and
calendar billing period. The unique invoice ID and deterministic ledger order
ID prevent duplicate grants. Each paid period is added to remaining prepaid
access (or to now if expired); the verified period can be 28–31 days rather
than a fixed 30 days. An incoherent period is held for operator review.
The existing transactional payment outbox and VPN node ACK are required before
access is updated. Closed contracts are checked hourly for 30 days to capture
late provider observations. Unknown parent IDs remain in review and must be
recovered via the owned manual check; the worker never creates a second invoice.

The customer can request cancellation from “Моя подписка” or the independent
web storefront. It is owner-bound and durable. The UI shows confirmation only
after the provider reports a terminal subscription state; ambiguous DELETE
requests are reconciled via authenticated reads before retry. Canceling does
not revoke previously paid access. A revoked/blocked account requests
cancellation of future debits while earlier paid invoices remain in the ledger
and access-epoch fencing prevents stale entitlement restoration.

Enable `LAVA_RECURRING_ENABLED=1` and keep `LAVA_RECURRING_ADMIN_ONLY=1` for
a closed real merchant smoke. Verify first monthly receipt, access ACK,
cancellation and the provider's renewal invoice/expiry schema. Only then open
new monthly purchases to all customers using `LAVA_RECURRING_ADMIN_ONLY=0`.
No test should create a real subscription or charge without the customer's
explicit authorization. With polling-only operation, provider refund and
chargeback review remains an operator responsibility.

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


## Checkout diagnostics

Search the bot and payment worker journal for `lava_payment` and the local
order UUID from the bot (the displayed order number omits the hyphens).
Events include the stage, a fixed reason code and, for an upstream HTTP
failure, only its numeric status. For example, `another_contract_open` is a
local guard before invoice creation; `http_rejected` at
`monthly_invoice_post` is a response from Lava. `reconciliation_required`
does not authorize a new POST or imply that payment was taken.
Logs do not contain buyer emails, authorization headers, payment links,
or upstream response text. No request should be replayed to obtain a log.
