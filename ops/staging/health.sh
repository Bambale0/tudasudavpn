#!/usr/bin/env bash
set -euo pipefail

for service in api agent bot firewall fulfillment xray; do
    if ! systemctl is-active --quiet "tudasudavpn-stage-$service.service"; then
        printf 'Staging service inactive: %s\n' "$service" >&2
        exit 1
    fi
done

certificate=/opt/tudasudavpn-stage/tls/control.pem
openssl x509 -in "$certificate" -noout -checkend 604800 >/dev/null

status=$(curl --silent --show-error --max-time 5 --cacert "$certificate" \
    --output /dev/null --write-out '%{http_code}' \
    https://127.0.0.1:24445/v1/nodes/00000000-0000-0000-0000-000000000001/desired)
test "$status" = 401
nft list table inet tudasudavpn_stage >/dev/null

counts=$(runuser -u postgres -- psql -X -A -t --field-separator=' ' \
    --set=ON_ERROR_STOP=1 --dbname=tudasuda_stg <<'SQL'
SELECT count(*), count(*) FILTER (
  WHERE last_seen > now() - interval '2 minutes'
    AND last_ack_at > now() - interval '2 minutes'
    AND applied_revision = desired_revision
)
FROM vpn_nodes
WHERE test_fulfillment AND token_digest IS NOT NULL;
SQL
)
read -r registered healthy <<<"$counts"
if (( registered < 1 || registered != healthy )); then
    printf 'Staging node synchronization: %s/%s healthy\n' "$healthy" "$registered" >&2
    exit 1
fi

heartbeat=/run/tudasudavpn-stage-fulfillment/cycle
if [[ ! -f "$heartbeat" ]]; then
    printf 'Fulfillment has not completed a cycle\n' >&2
    exit 1
fi
age=$(($(date +%s) - $(stat -c %Y -- "$heartbeat")))
if (( age < 0 || age > 120 )); then
    printf 'Fulfillment heartbeat is stale: %s seconds\n' "$age" >&2
    exit 1
fi

printf 'Staging checks passed: %s synchronized VPN node(s)\n' "$healthy"
