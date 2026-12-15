# Trial access

The private Telegram admin menu opens **Пробный доступ**. Configure a published
plan and a positive duration in days with the versioned command shown on its
card. Disabling a rule stops new claims. The trial starts disabled.

A Telegram account can claim at most one trial. An account with a paid order,
an existing subscription, a confirmed manual grant, or an active block cannot
claim a new trial. Concurrent taps share one record. Claims use the plan name
and duration captured at submission and cannot create a payment or revenue.
This protects one Telegram account and does not identify a person across
multiple accounts.

The test fulfillment worker can provision trials in manual-only mode. It first
publishes a credential on an approved test node, then waits for a fresh node
acknowledgment before exposing the configuration. The same node expiry logic
applies to trial credentials. Existing access changes that conflict with an
unfulfilled claim require review.
