# Subscription links

Leave VPN_SUBSCRIPTION_ORIGIN empty until the dedicated HTTPS endpoint is ready.
Set it to that origin and configure a separate Fernet key in
VPN_SUBSCRIPTION_LINK_KEY for the bot. Start the publishing app with
uvicorn tudasudavpn.subscription_links:app_factory --factory --no-access-log
behind a TLS reverse proxy. Disable URI access logs for this route, and disable
CDN/proxy caching. Do not send subscription URLs to analytics or error reports.

An active customer can copy a personal URL from **Моя подписка**. The server
looks up a hash and serves only the current active configuration. It returns
404 for invalid or replaced tokens, blocked or expired customers, revoked
subscriptions and configurations awaiting node acknowledgment. A renewal or
key reissue can change the profile served by the same URL. Replacing the URL
invalidates the old URL but does not replace a previously downloaded VPN key.

Clients that accept standard VLESS subscription lists can refresh the
Base64-encoded profile. Device-specific live tests are required before
advertising compatibility.
