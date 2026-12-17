# Lava.top integration (provider foundation; not enabled)

Official contract: https://developers.lava.top/ru and https://gate.lava.top/docs.

This change reserves explicit provider ownership in payment_orders. Existing
orders retain YooKassa ownership. The YooKassa worker and authenticated
notifications reject Lava orders even when test mode and shop scope match.

The isolated LavaTop transport supports a one-time RUB invoice through
POST /api/v3/invoice with the configured dynamic-price offer and exact amount
from the immutable local quote. It looks up the invoice through
GET /api/v2/invoices/{id}. It validates the provider invoice ID, one-time
contract type, order correlation in clientUtm and RUB receipt precision.
Creation is not payment confirmation. No caller enables this transport yet.

## Remaining before activation

- Confirm merchant approval for VPN services; publish a suitable dynamic-price
  offer and obtain its offerId. Configure API and webhook secrets in protected
  service credentials, never in the repository or logs.
- Bind authenticated buyer email and selected offer to the immutable order
  snapshot. Do not invent a buyer email. Confirm actual response schemas,
  currency, UTM round-trip and checkout URL with the merchant account.
- Route checkout, polling, refunds and fulfillment through an explicit provider
  registry. Reuse the existing order/outbox and node ACK lifecycle; do not
  issue an independent manual grant for a paid order. Keep YooKassa available.
- Atomically claim creation attempts before HTTP; no automatic repeat POST
  after an ambiguous response. Reconcile via authenticated invoice history
  and exact local correlation before allowing a replacement invoice.
- Compare observed amount against the immutable quote before marking paid.
  Persist provider invoice ownership and reject cross-provider callbacks.
- Authenticate incoming webhook using a distinct X-Api-Key secret, persist
  events idempotently and return promptly; re-fetch authoritative payment
  status via the authenticated API. Never trust a browser return.
- Handle refund.success and chargeback.initiated using their distinct event
  envelope and event_id. The documented examples do not identify the original
  invoice uniquely; unresolved associations must enter operator review, not
  trigger guessed revocation or fabricated refund totals.
- Verify checkout, canceled/paid/refunded/disputed payments, duplicate and
  delayed callbacks, restart/reconciliation, live node ACK and device access.
  Provide an independent HTTPS storefront for external payment providers;
  comply with Telegram rules for in-app digital services.

Do not deploy the migration or display Lava purchase buttons until the full
integration and migration/restore tests pass. No merchant requests are made
by the tests; fixtures are synthetic and not proof of actual account behavior.
