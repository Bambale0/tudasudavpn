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
key was revoked can require manual resolution. Reissuing an entitlement, manual
grant/extend and refund handling are separate follow-up work. No sales or live
deployment enabled. Restrict the bot environment and database permissions.
