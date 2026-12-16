# Guided Telegram administration

Tariff creation, editing and RUB pricing now have guided input from their
cards. The admin enters one value at a time by replying to the bot's prompt.
Before saving, the exact terms are shown; save and discard buttons are
bound to the actor's current draft UUID. Hidden-by-default creation and the
existing publication confirmation remain unchanged. The draft and tariff
write commit together, with the original tariff revision and audit rules.
A stale revision, repeated save or replaced draft never overwrites newer data.

User search opens a Telegram ID prompt. Broadcast creation selects the
audience by button, collects the text, and opens the existing audience
preview/confirmation; it never sends a broadcast from the input step.
Old commands still work for compatibility. /cancel abandons pending input.
Each prompt is valid for 15 minutes and is bound to the exact bot reply ID
and actor. Only private allowlisted administrators can start, answer or
confirm these flows. A lost response may require opening the relevant
card again, not repeating a financial operation. An abandoned draft is
replaced on the next wizard start; at most one row per administrator.

This PR covers these specific flows, not a complete bot UX audit. Customer-side ticket creation/reply, expense entry and device instructions remain follow-up work. No deployment or real payments are enabled here.

Audience preview creation and draft consumption share one transaction. If a
Telegram response is lost, the saved campaign remains visible under Broadcasts.

Manual issuance now opens a paginated tariff selector from a customer card,
then accepts a custom duration or '-' for the displayed plan duration. The
ordinary grant preview/confirmation and node ACK path are reused. The selected
plan revision is checked when materializing the grant, and repeated replies
cannot duplicate the draft. Server settings open label and capacity prompts
with a preview; the audited node setting update and wizard consumption commit
in one transaction. Existing /grant and /node_edit commands still work.

Marketing settings use the same draft store. Promo creation accepts code,
discount (percentage, RUB or bonus-only), bonus days, redemption limit and
optional UTC end date; enabling/disabling an existing code requires preview.
The referral rule selects a published tariff, bonus days and hold days;
turning the program off does not cancel already attributed rewards. Notice
rules retain their existing enabled state when editing text or timing; toggling
is separately confirmed. All save operations reuse the existing validation and
revision guards in one transaction. Legacy commands remain supported.

Trial settings now select a published plan and duration, or disable new claims
with confirmation. Content items can be edited/reset from their cards, including
photo upload as a reply to the prompt; preview precedes the versioned save.
Support agents can reply to an open ticket from its card, with confirmation,
credential-pattern rejection and revision checks. All three use the existing
services and atomically consume drafts. Customer ticket commands remain intact.
Support reply delivery is managed by the service notice rule.

Customers now open and reply to their own tickets with a preview and submit
button. Their draft kinds and callback routes are separate from privileged
writes; support ownership is checked again inside the save transaction.
Legacy commands remain available. Support reply notices use the existing queue.
The finance panel also accepts dated RUB expenses through date, amount and
description prompts, with a final preview and atomic idempotent recording.
Customer drafts and expenses reuse the same expiring draft store.

## Administrator dashboard

Both /admin and the back/refresh button render the same dashboard. The six
paired rows follow the approved layout; key management and masters reuse
existing customer cards and guided actions. Settings contains the bot editor,
trial and referral rules and notifications. Review and queue navigation is
preserved. All routes retain the private-chat allowlist check.

Counts are read from PostgreSQL, not the mockup. Active subscriptions use the
existing access predicate; expired counts include elapsed non-revoked
subscriptions. Revenue is verified gross RUB for the current UTC day and
calendar month, before refunds, scoped to the selected payment mode. Full
finance reports retain refund and expense details. The server count covers
registered, authorized nodes of the selected mode and requires fresh contact
and matching, freshly acknowledged revisions; it does not claim that a real
VPN client has connected. The buttons request Telegram's success style;
rendering and exact color depend on the Telegram client.
