#!/usr/bin/env bash
set -euo pipefail
umask 077

root=/var/backups/tudasudavpn-stage/daily
test "$(id -u)" -eq 0
test -r /etc/tudasudavpn-stage/api.env
install -d -m 0700 /var/backups/tudasudavpn-stage "$root"

temp=$(mktemp -d "$root/.partial.XXXXXXXX")
cleanup() {
    if [[ -d "$temp" ]]; then
        rm -f -- "$temp/postgresql.dump" "$temp/SHA256SUMS"
        rmdir -- "$temp"
    fi
}
trap cleanup EXIT

runuser -u postgres -- pg_dump --format=custom tudasuda_stg > "$temp/postgresql.dump"
test -s "$temp/postgresql.dump"
pg_restore --list "$temp/postgresql.dump" >/dev/null
(cd "$temp" && sha256sum postgresql.dump > SHA256SUMS)
destination="$root/$(date -u +%Y%m%dT%H%M%SZ)-${temp##*.}"
mv --no-target-directory -- "$temp" "$destination"
printf 'Staging database backup verified: %s\n' "$destination"
