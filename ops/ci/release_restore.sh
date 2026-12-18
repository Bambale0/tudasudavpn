#!/usr/bin/env bash
# Synthetic legacy backup -> restore -> upgrade. Never run against staging/prod.
set -euo pipefail
umask 077
[[ "$GITHUB_ACTIONS" = true ]]
[[ "$PG_CONTAINER" =~ ^[0-9a-f]{12,64}$ ]]
legacy=vpn_release_legacy
restored=vpn_release_restored
scratch=$(mktemp -d)
cleanup() {
    rm -f -- "$scratch/legacy.dump" "$scratch/SHA256SUMS"
    rmdir -- "$scratch"
}
trap cleanup EXIT
pg() {
    docker exec -i "$PG_CONTAINER" "$@"
}
db_url() {
    printf 'postgresql+psycopg://vpn_test:vpn_test@localhost:5432/%s' "$1"
}
pg createdb -U vpn_test "$legacy"
pg createdb -U vpn_test "$restored"
DATABASE_URL=$(db_url "$legacy") alembic upgrade 0018_subscription_links
pg psql -X -U vpn_test --dbname="$legacy" --set=ON_ERROR_STOP=1 <<'SQL'
INSERT INTO telegram_users (id, blocked, access_revision)
VALUES (101,false,1),(102,false,3),(103,true,2),(104,false,4);
INSERT INTO customer_access_events (user_id,actor_id,action,access_revision)
VALUES (102,999,'block',2),(102,999,'unblock',3),(104,999,'revoke',4);
INSERT INTO vpn_plans (id,name,duration_days,price_stars,price_kopecks,published)
VALUES (1,'Synthetic test',30,100,100000,true);
INSERT INTO payment_orders
    (id,user_id,plan_id,plan_revision,plan_name,duration_days,amount_kopecks,status,paid_at,return_url)
SELECT ('00000000-0000-0000-0000-' || lpad(id::text,12,'0'))::uuid,
       id,1,1,'Synthetic test',30,100000,'paid',now(),'https://example.invalid'
FROM telegram_users;
INSERT INTO payment_fulfillment (order_id,processed_at)
SELECT id,CASE WHEN user_id=104 THEN now() END FROM payment_orders;
UPDATE payment_orders SET refunded_kopecks=1000 WHERE user_id=104;
INSERT INTO payment_refund_observations (order_id,total_kopecks)
SELECT id,1000 FROM payment_orders WHERE user_id=104;
INSERT INTO vpn_subscriptions (user_id,plan_name,expires_at,revoked_at)
VALUES (104,'Synthetic test',now()+interval '30 days',now());
SQL

pg pg_dump -U vpn_test --format=custom "$legacy" > "$scratch/legacy.dump"
(cd "$scratch" && sha256sum legacy.dump > SHA256SUMS && sha256sum --check SHA256SUMS)
pg pg_restore -U vpn_test --exit-on-error --dbname="$restored" < "$scratch/legacy.dump"
DATABASE_URL=$(db_url "$restored") alembic upgrade head
DATABASE_URL=$(db_url "$restored") alembic check
pg psql -X -U vpn_test --dbname="$restored" --set=ON_ERROR_STOP=1 <<'SQL'
DO $$
BEGIN
    IF (SELECT count(*) FROM telegram_users) <> 4
       OR (SELECT count(*) FROM vpn_plans WHERE admin_only AND price_kopecks=10000) <> 1
       OR (SELECT count(*) FROM payment_orders) <> 4
       OR (SELECT sum(amount_kopecks) FROM payment_orders) <> 400000
       OR (SELECT sum(refunded_kopecks) FROM payment_orders) <> 1000
       OR (SELECT count(*) FROM customer_access_events) <> 3
       OR (SELECT count(*) FROM payment_fulfillment) <> 4
       OR (SELECT count(*) FROM payment_refund_observations) <> 1
       OR (SELECT count(*) FROM vpn_subscriptions WHERE revoked_at IS NOT NULL) <> 1
       OR (SELECT count(*) FROM payment_orders WHERE access_epoch=0
           AND user_id IN (102,103)) <> 2
       OR (SELECT count(*) FROM payment_orders WHERE access_epoch=1
           AND user_id IN (101,104)) <> 2
       OR (SELECT count(*) FROM telegram_users WHERE access_epoch=1) <> 4
       OR (SELECT count(*) FROM payment_orders WHERE discount_kopecks=0
           AND promo_bonus_days=0 AND promo_code IS NULL) <> 4 THEN
        RAISE EXCEPTION 'Legacy restore invariant failed';
    END IF;
END $$;
SQL
# Confirm the source database was untouched by the upgrade.
test "$(pg psql -X -U vpn_test --dbname="$legacy" -At \
    -c 'SELECT version_num FROM alembic_version')" = 0018_subscription_links
printf 'Release restore: legacy archive checksum, restore, head upgrade and ledger invariants OK\n'
