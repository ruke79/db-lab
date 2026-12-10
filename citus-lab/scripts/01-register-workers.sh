#!/usr/bin/env bash
# コーディネータにワーカ 3 台を登録する。
#
# Citus はワーカの一覧を pg_dist_node というカタログで持っている。
# citus_add_node() でワーカを教えると、以後、分散テーブルのシャードがワーカへ散る。
#
# （旧い関数名 master_add_node は citus_add_node に変わった。ここでは新しい名前を使う。）
set -euo pipefail

COORD="citus-coordinator"
PSQL="psql -U postgres -d shardlab -v ON_ERROR_STOP=1"

echo "[wait] すべてのノードが起きるまで待つ..."
for c in citus-coordinator citus-worker1 citus-worker2 citus-worker3; do
  until docker exec "$c" pg_isready -U postgres -d shardlab >/dev/null 2>&1; do
    sleep 2
  done
  echo "  [ok] $c"
done

echo "[register] ワーカの登録..."
# コンテナの名前がそのままネットワーク上のホスト名になる（compose の既定のネットワーク）
docker exec -i "$COORD" $PSQL <<SQL
SELECT citus_set_coordinator_host('citus-coordinator', 5432);
SELECT citus_add_node('citus-worker1', 5432);
SELECT citus_add_node('citus-worker2', 5432);
SELECT citus_add_node('citus-worker3', 5432);
SQL

echo "[verify] 登録されたワーカ:"
docker exec -i "$COORD" $PSQL -c "SELECT nodename, nodeport, isactive FROM pg_dist_node ORDER BY nodename;"

echo
echo "次: ./scripts/02-setup-tables.sh"
