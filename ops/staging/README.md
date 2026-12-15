# Staging operations

These units target the Ubuntu staging layout with PostgreSQL 16, local Xray and
control API listeners, and the isolated bot and fulfillment services.
Install backup.sh and health.sh under /usr/local/libexec/tudasudavpn-stage as
root-owned mode 0755 scripts. Install the two service and two timer files under
/etc/systemd/system as root-owned mode 0644 files. Run systemd-analyze verify,
reload systemd and start both one-shot services. Enable the timers after both
one-shot services succeed.

Install fulfillment-preflight.sh in the same scripts directory and
fulfillment-health.conf as a drop-in for tudasudavpn-stage-fulfillment.service.
The preflight validates the worker configuration, database and authorized test
node registry without processing work or contacting YooKassa. Restart the
test fulfillment worker before running the health service. The health service
requires a completed fulfillment cycle within two minutes. This signal shows
the loop is progressing. Review queue age and journals for individual jobs.

The database backups are root-readable local PostgreSQL archives with SHA-256
checksums. Run sha256sum -c SHA256SUMS within a selected archive directory.
Restore into a separately named scratch database with pg_restore --exit-on-error.
Verify the Alembic revision, node and entitlement state, then exercise the VPN
lifecycle using that scratch copy. Keep encryption and bot credentials in
separately protected backups. The staging timers do not provide off-host
retention or operator paging.

Inspect the health and backup journals through systemd. The health check covers
unit activity, the staging firewall table, local TLS and recent desired-state
acknowledgments. It flags a local API certificate with less than seven days
remaining. A real external VPN test is still required after data-plane changes.
