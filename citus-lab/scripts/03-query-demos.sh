#!/usr/bin/env bash
# 交差シャードのクエリを EXPLAIN と一緒に実行する。
#
# クエリごとに:
#   1) EXPLAIN で「いくつのワーカ / シャードへ行ったか」を見せ
#   2) 実際の実行時間を測る
#
# 見るところ: single-shard のクエリ（単一顧客）と multi-shard のクエリ（全件の集計）で
#             実行計画がどう違うか。
set -euo pipefail
cd "$(dirname "$0")/.."

COORD="citus-coordinator"
PSQL="psql -U postgres -d shardlab -v ON_ERROR_STOP=1"

# sql/03 の @NAME コメントで区切られたクエリを一つずつ抜き出して実行する
run_named() {
  local name="$1"
  # @NAME <name> の次の行から、次のセミコロンまでを抜き出す
  local query
  query=$(awk -v name="$name" '
    $0 ~ "@NAME " name "$" { grab=1; next }
    grab && /@NAME/ { grab=0 }
    grab { print }
  ' sql/03-cross-shard-queries.sql | sed '/^--/d' | awk 'NF')

  echo
  echo "════════════════════════════════════════════════════════════"
  echo "  $name"
  echo "════════════════════════════════════════════════════════════"
  echo "$query" | sed 's/^/  /'
  echo
  echo "── 実行計画（いくつのワーカへ行くか） ──"
  docker exec -i "$COORD" $PSQL -c "EXPLAIN (VERBOSE false) $query" 2>&1 | sed 's/^/  /'
  echo
  echo "── 実際の実行 ──"
  docker exec -i "$COORD" $PSQL -c "\timing on" -c "$query" 2>&1 | tail -15 | sed 's/^/  /'
}

echo "交差シャードのクエリのデモ"
echo "single_customer は 1 つのワーカへ、global / revenue / bestsellers は全ワーカへ行きます。"

run_named single_customer_join
run_named four_way_join_single_customer
run_named global_aggregate
run_named revenue_by_region
run_named bestsellers_by_category

echo
echo "════════════════════════════════════════════════════════════"
echo "見るところ:"
echo "  - single_customer のクエリ: 'Task Count: 1'（ワーカ 1 台だけ）"
echo "  - global / revenue のクエリ: 'Task Count: 32'（すべてのシャードを並列）"
echo "  4 重結合が単一顧客なら 1 つのワーカで終わる = co-location の効き"
echo "════════════════════════════════════════════════════════════"
