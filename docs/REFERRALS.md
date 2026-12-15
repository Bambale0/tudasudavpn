# Referral program (disabled until configured)

Admin: /admin → Партнёрская программа. Configure using
/ref_config REV on PLAN_ID BONUS_DAYS HOLD_DAYS, or /ref_config REV off.
The first revision is 0. No commercial values are assumed. Disabling stops
new attribution, not review of previously promised bonuses. Rules are frozen
at attribution, which occurs only on the first private /start with a valid
opaque code. Existing accounts cannot be rebound, administrators and blocked
accounts cannot earn new referrals, and self-referrals are rejected.

Users see a personal Telegram invite URL and counts of invitations, approved
bonuses and delivered bonuses. Approval requires a locally verified, fulfilled,
unrefunded RUB order and a configurable wait after fulfillment. The admin
confirms the candidate; the unique referral/award/grant transaction prevents
duplicate bonuses even after retries. Bonuses are subscription days, never
payment rows or fictitious revenue. The normal worker rechecks the source
payment using the configured test payment adapter before preparing and
finalizing the grant, and waits for node ACK. Payment-disabled staging cannot
issue referral rewards. Ordinary manual grants remain unaffected.

The first version uses manual approval and no cash, multi-level commission,
automatic clawback, or payout. Refunds after a bonus was issued require manual
review; the admin summary counts source orders with refunds. A refund or
uncertain payment before finalization holds the bonus for review; a prepared
key may still require operator revocation. No actual payment or deployment
is enabled here. Anti-abuse checks are account-level, not a proof of identity.
