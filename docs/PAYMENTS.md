# YooKassa: isolated test payment backend

YooKassa is the primary RUB provider for an independent website. In-Telegram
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

Set `CHECKOUT_ORIGIN` to the public HTTPS origin and register its
`/auth/telegram/callback` URL with BotFather. Put the Telegram Login client ID,
client secret and a random session secret generated with at least 32 bytes
of entropy in the protected environment. Keep the default RS256 signing
algorithm. Serve the storefront behind a TLS proxy with request size and
rate limits and redact the OAuth callback query from proxy logs. Keep the
payment worker active so an ambiguous provider timeout can recover.

Test shop only: set YOOKASSA_TEST_ENABLED=1, YOOKASSA_SHOP_ID and
YOOKASSA_SECRET_KEY in the protected environment. The adapter rejects non-test-prefixed secrets before sending requests and
responses without test=true. Use only a separately configured test shop. Run the separate worker via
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
before a new grant. No automatic refund or production payment is enabled.
