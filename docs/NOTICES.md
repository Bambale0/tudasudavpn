# Service notices

The private Telegram admin menu opens **Уведомления**. Each rule has a revision,
an enabled flag, a delay in hours and its own plain-text template. The reminder
offset means hours before expiry. All other offsets mean hours after the event.
Use the /notice_edit command displayed on the rule card. The {plan} placeholder
is available for all templates. The {expiry} placeholder is available for access
and expiry events and uses UTC.

The events are verified payment, access after a fresh node acknowledgment,
upcoming expiry and elapsed expiry. The worker checks the source again before
sending and skips refunded orders, blocked users and stale subscription dates.
News opt-in applies to broadcasts. Service notices contain no credential or
checkout link.

Rules start disabled and do not send a backlog from before activation. A worker
outage of up to one day can be caught up while the underlying event remains
valid. PostgreSQL deduplicates delivery. The worker retries explicit Telegram
rate limits, with at most five attempts. A crash or uncertain send is recorded
as unknown and is not sent again automatically.

For an authorized staging test, configure the test bot and database, enable the
specific rules in the admin menu and run python -m tudasudavpn.notice_worker
with SERVICE_NOTICES_ENABLED=1. Set SERVICE_NOTICES_RATE to 1–10 messages
per second and account for the broadcast worker's separate limit.

Support reply notices are a separate rule, disabled by default, using the
same worker and dedupe queue. A reply is eligible only after rule activation.
The notification contains no ticket text or title and opens the caller's own
support inbox. The rule has no template variables. Blocked users are skipped.
