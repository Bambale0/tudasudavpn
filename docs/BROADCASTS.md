# Broadcasts

Users opt in explicitly via News or /subscribe_updates and can opt out via
/stop_updates. All existing accounts default to opted out. Admins can create
a plain-text draft using /broadcast all|active|inactive followed by the text.
The audience is materialized in PostgreSQL at preview time and never expanded
afterward. Confirm or cancel as the same administrator. Confirmation expires
after ten minutes. Subsequent status views show exact recipient accounting.
Opt-outs and blocked accounts are checked again before send. A cancellation
stops pending recipients; it cannot undo a request already sent to Telegram.

The sender is disabled by default (BROADCAST_ENABLED=0). To operate an authorized
test environment, enable it explicitly and run python -m tudasudavpn.broadcast_worker.
Set BROADCAST_RATE (1..20 requests/sec, default 5); use one worker per bot/database.
Keep BOT_TOKEN and ADMIN_IDS in the protected environment. The worker refuses
campaigns from removed administrators at claim time. A PostgreSQL session lock
guards against concurrent worker processes. Telegram 429 responses are retried
with retry_after and a maximum of five attempts. A network timeout, unexpected
response or crash while sending is ambiguous: mark unknown, never automatically
resend. Telegram does not provide an idempotency key for sendMessage. No claim
of exactly-once delivery. A very narrow opt-out/cancel race remains between
the final check and Telegram accepting the send.

Only text broadcasts are implemented here. Media, configurable subscription
expiry reminders, editing a draft in place, and delivery telemetry beyond
per-recipient state remain separate. No real broadcast was sent by this change.

The pending retry deadline also gates new worker instances after restart. A lost
lock-session identity fails closed. PostgreSQL and Telegram cannot participate in
one transaction, so an already in-flight request remains inherently ambiguous.
