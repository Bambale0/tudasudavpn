# YooKassa: test and explicitly authorized live payment backend

Legacy YooKassa operations remain supported for historical RUB orders.
After the Lava cutover (PAYMENT_NEW_PROVIDER=lava_top), do not open new YooKassa
checkout; follow LAVA_TOP.md for new sales. The historical instructions below
also describe the explicit rollback or isolated test route. In-Telegram
digital sales remain subject to the Telegram Stars requirement.

Configure a RUB price via the admin card's /plan_rub command (separate from
Stars). The authenticated web service must resolve the customer identity on the
server, then call Billing.create_order with a stable request UUID, customer ID,
plan ID/revision and trusted HTTPS return URL. It must not expose arbitrary
customer IDs or return URLs to browser input. Call reconcile to create/read
the payment; redirect only to the verified provider's checkout URL.

Run the independent storefront with
`uvicorn tudasudavpn.checkout:app_factory --factory --no-access-log`.
It creates one order per signed purchase intent and sends the customer to the
YooKassa-hosted checkout. The browser does not supply a trusted identity,
price or return URL. Order status comes from the payment service, never from
the browser's return URL.

On the isolated staging bot, set `BOT_YOOKASSA_TEST=1` alongside the
test shop settings to exercise RUB checkout without the storefront. Test buttons
appear in the private catalog for any user. Selecting a tariff
creates a test order and returns a button opening the hosted YooKassa form. The
same button on the same catalog message retries the same order. Open a new
catalog to start another test order. Keep the existing payment and fulfillment
workers running to observe the test payment and provision staging access.

The shared catalog handler also supports initializing live RUB orders with
`BOT_YOOKASSA_LIVE=1` and `YOOKASSA_MODE=live`, `YOOKASSA_LIVE_ENABLED=1`.
This opt-in is off by default. It returns a provider-hosted HTTPS form, not a
payment form in the bot. Use it only on a channel where this flow is permitted
and after merchant, fulfillment and end-to-end gates pass. Old test callbacks
are rejected in live mode and vice versa. A repeated click on the same
catalog message reuses the order UUID; authenticated reconciliation remains
the only source of payment success.

Set `CHECKOUT_ORIGIN` to the public HTTPS origin and register its
`/auth/telegram/callback` URL with BotFather. Put the Telegram Login client ID,
client secret and a random session secret generated with at least 32 bytes
of entropy in the protected environment. Keep the default RS256 signing
algorithm. Serve the storefront behind a TLS proxy with request size and
rate limits and redact the OAuth callback query from proxy logs. Keep the
payment worker active so an ambiguous provider timeout can recover.

For staging, keep YOOKASSA_MODE=test (the default), YOOKASSA_TEST_ENABLED=1,
YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY in the protected environment.
The adapter checks the test_ prefix and requires test=true in provider responses.
Use a separately configured test shop. Run the separate worker via
python -m tudasudavpn.payments. Run the webhook app with
uvicorn tudasudavpn.payment_api:app_factory --factory behind HTTPS with request
size/rate limits, no body logging and YooKassa source-IP verification at the
proxy. Configure payment.succeeded, payment.canceled, payment.waiting_for_capture
and refund.succeeded.
The handler re-fetches the payment by ID over authenticated HTTPS; it never
trusts the notification's payment status or amount. If verification fails,
returns 503 so delivery can retry. Polling is an independent recovery route.
For the first 15 minutes after order creation, a verified pending response
schedules another check in 15 seconds. Older orders and failed checks keep
the five-minute interval.

Orders are immutable snapshots. Idempotence-Key is the order UUID; after 23h
without a provider ID the ambiguous order moves to review, not a new POST.
A successful verified payment atomically writes a paid order and one durable
fulfillment item. See FULFILLMENT.md for isolated test-node activation.
Payment worker retries the same order, not a new charge.

Refunds are initiated in YooKassa. On a refund webhook the service fetches the
refund by ID and then fetches the payment by the verified payment ID. The
payment worker also rechecks paid orders for missed webhooks. Only authenticated
RUB totals are recorded. The order retains its gross paid amount and each
observed increase in the cumulative refunded amount is retained for audit.

Before live sales: authenticated web checkout and identity binding, shop and
receipt/fiscalization requirements, chargeback reconciliation, a workflow for
partial and conflicting refunds, test-shop smoke and real VPN provisioning. Do not mark
the subscription active just because the payment is paid.

References:
- https://yookassa.ru/developers/using-api/interaction-format
- https://yookassa.ru/developers/payment-acceptance/getting-started/payment-process
- https://yookassa.ru/developers/using-api/webhooks
- https://core.telegram.org/bots/payments-stars

## Administrative revocation fence

Each purchase intent snapshots the customer's access epoch under the same row
lock used for block/revoke. Block and revoke advance the epoch; unblock and
ordinary renewals do not. Fulfillment rechecks it before preparing or
finalizing access. Payment observations and refunds remain durable, but stale
orders enter operator review instead of restoring revoked access. Existing
provider checkout links may still complete; money must be reconciled, not
silently dropped. The migration conservatively fences unresolved legacy
orders for accounts with past block/revoke events or an active block. Stop
old fulfillment writers before migration; downgrade requires reconciliation.
A prepared or historically revoked subscription may require manual resolution
before a new grant. No automatic refund is enabled. Live credentials do not activate sales by themselves.

## Explicit commercial cutover

Do not start live workers or publish a live storefront until the release gates,
merchant setup, receipts/fiscalization and authenticated HTTPS checkout have
been verified. Stop old writers before migration 0030. The migration records
all historical orders and expenses as test; it never deletes or converts them.
New orders bind the provider mode and shop ID. Old checkout intents, orders,
provider notifications and polling jobs cannot be replayed in the other mode.
Legacy test orders without a recorded shop ID remain test-only: reconcile them
with the original test shop before replacing its credentials.

For an authorized live deployment, set YOOKASSA_MODE=live and
YOOKASSA_LIVE_ENABLED=1 consistently in the protected environment of the
payment worker, webhook, storefront, bot and fulfillment services. Replace
both YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY with the live shop's values;
remove BOT_YOOKASSA_TEST=1. The live adapter requires a live_ secret and an
authenticated provider response with test=false. Do not copy test secrets,
orders or callbacks into the live shop. The independent authenticated web checkout remains available.
The bot's test RUB buttons are disabled in live mode. The optional live catalog
handler is controlled separately by BOT_YOOKASSA_LIVE; leave it disabled until
the authorized channel and live release gates are verified.

Before enabling live checkout, configure VPN_LIVE_FULFILLMENT_ENABLED=1 and
an explicitly authorized VPN_LIVE_NODES_JSON pool (or VPN_LIVE_NODE_ID and
VPN_LIVE_CONFIG_TEMPLATE). It must consist of registered non-test nodes.
Do not change a test node's classification merely to pass this check. Run
fulfillment --check-config, test the node and ensure the service is running.
Review old staging assignments, unfinished grants, trials, reissues,
refunds and referral awards before cutover: assignments to test nodes are not
silently moved, old awards are not duplicated, and the historical data remains
available. Reconcile unresolved test orders using test credentials, not live
credentials. Run only one fulfillment mode against a database at a time.
Finance and referral views select the configured mode; historical test payments
and expenses do not become commercial revenue.

No live keys, host addresses or secrets belong in Git. Activation still
requires operator approval and a measured end-to-end smoke on the live stack.
