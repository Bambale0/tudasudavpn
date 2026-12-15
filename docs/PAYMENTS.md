# YooKassa: isolated test payment backend

YooKassa is the primary RUB provider for an independent website. In-Telegram
digital sales remain subject to the Telegram Stars requirement. No Telegram
payment links or purchases are enabled by this PR.

Configure a RUB price via the admin card's /plan_rub command (separate from
Stars). The authenticated web service must resolve the customer identity on the
server, then call Billing.create_order with a stable request UUID, customer ID,
plan ID/revision and trusted HTTPS return URL. It must not expose arbitrary
customer IDs or return URLs to browser input. Call reconcile to create/read
the payment; redirect only to the verified provider's checkout URL. No public
checkout endpoint exists yet.

Test shop only: set YOOKASSA_TEST_ENABLED=1, YOOKASSA_SHOP_ID and
YOOKASSA_SECRET_KEY in the protected environment. The adapter rejects responses
without test=true. Never use live credentials here; a live POST could create a
real payment before a response is rejected. Run the separate worker via
python -m tudasudavpn.payments. Run the webhook app with
uvicorn tudasudavpn.payment_api:app_factory --factory behind HTTPS with request
size/rate limits, no body logging and YooKassa source-IP verification at the
proxy. Configure payment.succeeded, payment.canceled and payment.waiting_for_capture.
The handler re-fetches the payment by ID over authenticated HTTPS; it never
trusts the notification's payment status or amount. If verification fails,
returns 503 so delivery can retry. Polling is an independent recovery route.

Orders are immutable snapshots. Idempotence-Key is the order UUID; after 23h
without a provider ID the ambiguous order moves to review, not a new POST.
A successful verified payment atomically writes a paid order and one durable
fulfillment item. No automatic subscription activation is introduced yet.
Payment worker retries the same order, not a new charge.

Before live sales: authenticated web checkout and identity binding, shop and
receipt/fiscalization requirements, refund/chargeback reconciliation (including
already-paid orders), queue consumer with idempotent entitlement provisioning,
audited manual review, test-shop smoke and real VPN provisioning. Do not mark
the subscription active just because the payment is paid.

References:
- https://yookassa.ru/developers/using-api/interaction-format
- https://yookassa.ru/developers/payment-acceptance/getting-started/payment-process
- https://yookassa.ru/developers/using-api/webhooks
- https://core.telegram.org/bots/payments-stars
