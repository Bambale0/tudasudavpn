# Lava.top recurring payments — integration contract and release gates

The existing dynamic-price DIGITAL_PRODUCT offer is strictly one-time. A recurring
contract requires a distinct SUBSCRIPTION product with a published RUB MONTHLY
price. The provider does not expose a product creation endpoint in its documented
API; create the subscription levels in the author cabinet and then read their
offer IDs and prices via GET /api/v2/products. Never convert the existing
one-time offer or use a dynamic amount for a subscription.

The `LavaRecurring` transport verifies the monthly offer and its exact minor-unit
price, issues a first-checkout request without a dynamic amount, retrieves the
initial and renewal invoices by ID, validates identity, terminal status, amount,
currency, parent contract and paid expiration, discovers renewals via the parent
subscription, and supports a provider cancellation request. The transport is
**not wired to a public purchase route, scheduled worker or automatic VPN grant**.
Synthetic contract tests are not evidence of real recurring payment acceptance.

## Required durable orchestration before activation

- Map each published VPN tariff to an approved subscription offer and validate
  it against the current catalog at checkout; keep recurring pricing distinct
  from one-time prices. The initial customer action must disclose the exact
  amount, period and automatic renewal; it must record explicit opt-in.
- Persist the immutable agreement before the POST: owner, plan revision, fixed
  price, period, first order ID, offer ID and encrypted original buyer email.
  Enforce one active agreement per allowed scope. Reuse the existing durable
  invoice attempt claim. A lost POST response is reconciled by the first
  invoice type and exact correlation, not repeated.
- After the first verified paid invoice, keep the parent contract ID and paid
  period. Discover subsequent renewal IDs through authenticated
  GET /api/v1/subscriptions/{parent} and verify each individually. The renewal
  listing alone must not grant access. Use a unique provider invoice ID plus
  the existing transactional payment ledger and outbox; late payments and
  worker restarts must not duplicate extensions.
- Preserve the 15-second initial invoice checks and five-minute limit. Future
  auto-renewals occur outside that window and require a separate durable
  subscription discovery schedule; distinguish discovery from individual
  invoice reconciliation. No incoming webhook is required.
- Paid period semantics need product acceptance: MONTHLY is not always 30 days.
  Confirm the actual paid interval and provider expiry schema with a real
  first payment and a renewal before wiring entitlement extensions.
- Customer cancellation must verify ownership, send the original buyer email
  and confirm the provider subscription state; cancel future charges without
  revoking already paid access. Retain the immutable encrypted billing
  contact even if the user's saved email is changed. Handle timeout, expired
  or failed renewal, refund/dispute review and blocked customers. Do not retry
  an ambiguous cancellation or create another agreement blindly.
- Public Telegram digital service checkout follows the existing Stars
  restriction. Any Lava recurring purchase belongs in an approved independent
  checkout, with a restricted admin smoke before commercial activation.

Real offers, a real paid recurring checkout, correct subsequent invoice
identity/amount/expiry, cancellation, node ACK and device access remain release
gates. No live recurring charge is performed by the transport or its tests.
