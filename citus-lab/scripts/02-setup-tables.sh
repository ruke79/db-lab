#!/usr/bin/env bash
# スキーマの作成 + 分散 / 参照テーブルの指定 + データの投入。
set -euo pipefail
cd "$(dirname "$0")/.."

COORD="citus-coordinator"
PSQL="psql -U postgres -d shardlab -v ON_ERROR_STOP=1"

echo "[1/2] スキーマ + 分散 / 参照テーブルの作成..."
docker exec -i "$COORD" $PSQL < sql/01-schema.sql

echo "[2/2] データの投入（数十万行、少しかかる）..."
docker exec -i "$COORD" $PSQL < sql/02-seed.sql

echo
echo "── シャードの分布の確認 ──"
docker exec -i "$COORD" $PSQL -c "
SELECT logicalrelid AS table_name,
       count(*) AS shard_count
FROM pg_dist_shard
GROUP BY logicalrelid
ORDER BY logicalrelid;
"

echo "── ワーカごとのシャードの数（分散が均等か） ──"
docker exec -i "$COORD" $PSQL -c "
SELECT nodename, count(*) AS shards
FROM pg_dist_shard_placement p
JOIN pg_dist_node n USING (groupid)
GROUP BY nodename
ORDER BY nodename;
"

echo
echo "次: ./scripts/03-query-demos.sh"
