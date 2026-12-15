# Customer administration

In /admin choose Users. Select a paginated ID or use /user Telegram_ID.
Cards show registration, subscription, assignment state, recent five orders,
unprocessed fulfillment count and outstanding node revocations. They never
display the VPN secret. Username search is not implemented (IDs are authoritative).

Blocking denies future checkout and fulfillment and removes a managed VPN
credential. Revoke removes a credential without blocking future purchases.
The user lock and central node snapshot change are in one PostgreSQL transaction,
with audit and revision validation. The existing paid order worker uses the same
user lock. Pending orders are preserved for review, not deleted or refunded.
Unblock does not restore a revoked key or subscription. Administrator IDs cannot
be targeted in the Telegram interface. Imported unmanaged configurations are
rejected rather than reported as revoked. The bot needs CONTROL_ENCRYPTION_KEY
for managed-key revocation; without it the operation fails closed.

A revocation is pending until the node ACKs the revision; offline nodes and
already-established sessions may still pass traffic. A queued paid order whose
key was revoked can require manual resolution. Reissuing revoked entitlements and refund handling are separate follow-up work. No sales or live
deployment enabled. Restrict the bot environment and database permissions.

Manual issuance/extension on the isolated test node: open a customer card, choose
«Выдать / продлить», select the plan ID, and submit /grant with the displayed
customer revision and optional custom days. Confirm within ten minutes in the
same administrator account. Confirmed requests are separate from payment records.
The shared fulfillment worker waits for the node ACK before finalizing. Repeated
confirmations are idempotent; blocked or changed customer access requires review.
Revoked or unmanaged subscriptions are not reissued automatically. No live sales.

Cancel permanently invalidates an unconfirmed request; a confirmed request cannot
be silently canceled using the old preview. A repeated cancellation is harmless.

After a managed revoke/block and subsequent unblock, an administrator may
explicitly confirm a new manual grant. The worker waits for the old node's
revocation ACK, starts a new term from now, generates a different key and
clears the revoked marker only after the new ACK. Stale prepared jobs are
ignored as blockers only when a later audited administrative revoke/block
superseded their target revision; their financial and audit records remain.
Prior orders and referral rewards do not reactivate a revoked subscription.
A new paid order against a retained revoked subscription still requires
operator review. Unmanaged configurations remain fail-closed. ACK proves
configured key removal, not termination of already-open client connections.
