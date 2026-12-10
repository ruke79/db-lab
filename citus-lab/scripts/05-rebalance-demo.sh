#!/usr/bin/env bash
# シャードのリバランスのデモ。
#
# sharding-lab で手で作ったリシャーディング（dual-write -> backfill -> cutover）を、
# Citus は rebalance_table_shards() 一回でやる。無停止で。
set -uo pipefail
cd "$(dirname "$0")/.."

COORD="citus-coordinator"
PSQL="psql -U postgres -d shardlab -v ON_ERROR_STOP=1"

echo "── いまのワーカごとのシャードの分布 ──"
docker exec -i "$COORD" $PSQL -c "
SELECT nodename, count(*) AS shards
FROM pg_dist_shard_placement p JOIN pg_dist_node n USING (groupid)
WHERE n.noderole = 'primary'
GROUP BY nodename ORDER BY nodename;
"

echo
echo "リバランスを試すには、新しいワーカを足したあとに:"
echo "  SELECT citus_add_node('citus-worker4', 5432);"
echo "  SELECT rebalance_table_shards();"
echo
echo "Citus がシャードを新しいワーカへ移している間も、クエリは処理され続ける。"
echo "sharding-lab で状態機械として苦労して作った無停止リシャーディングを、"
echo "Citus はこの関数一つで提供する（内部では論理複製を使う）。"
echo
echo "リバランスの進み方はこのビューで見る:"
echo "  SELECT * FROM citus_rebalance_status();"
