#!/usr/bin/env bash
# 実際の Citus クラスタでの検証。README が「未検証」としている分散の実行計画・
# co-location・ワーカの構成を、ここで断定する。
set -uo pipefail
C="docker exec -i citus-coordinator psql -U postgres -d shardlab -tA -c"
PASS=0; FAIL=0
ok(){ echo "  [PASS] $*"; PASS=$((PASS+1)); }; bad(){ echo "  [FAIL] $*"; FAIL=$((FAIL+1)); }

echo "── C1. ワーカ 3 台の登録 ──"
w=$($C "SELECT count(*) FROM pg_dist_node WHERE noderole='primary' AND groupid<>0" 2>/dev/null)
[ "$w" = "3" ] && ok "ワーカ 3 台" || bad "ワーカの数がおかしい($w) — 01-register-workers.sh を確認"

echo "── C2. co-location: customers / orders / order_items が同じグループ ──"
g=$($C "SELECT count(DISTINCT colocationid) FROM pg_dist_partition WHERE logicalrelid::text IN ('customers','orders','order_items')" 2>/dev/null)
[ "$g" = "1" ] && ok "三つのテーブルが単一の colocation グループ" || bad "colocation が分かれている(グループ $g 個)"

echo "── C3. 実行計画: 単一顧客=Task 1、全件集計=Task>1 ──"
t1=$($C "EXPLAIN SELECT * FROM orders WHERE customer_id=12345" 2>/dev/null | grep -oP 'Task Count: \K[0-9]+' | head -1)
tn=$($C "EXPLAIN SELECT count(*) FROM orders" 2>/dev/null | grep -oP 'Task Count: \K[0-9]+' | head -1)
[ "$t1" = "1" ] && ok "単一顧客のクエリ Task=1（co-location の効き）" || bad "単一顧客 Task=$t1"
[ "${tn:-0}" -gt 1 ] && ok "全件の集計 Task=$tn（並列に分散）" || bad "全件の集計 Task=$tn"

echo "── C4. 参照テーブル: products が全ワーカに配置 ──"
r=$($C "SELECT count(*) FROM pg_dist_shard_placement p JOIN pg_dist_shard s USING(shardid) WHERE s.logicalrelid='products'::regclass" 2>/dev/null)
[ "${r:-0}" -ge 3 ] && ok "products の配置 ${r} か所（全ワーカに複製）" || bad "参照テーブルの配置がおかしい($r)"

echo "── C5. 分散トランザクション: 複数顧客の原子的なロールバック ──"
before=$($C "SELECT tier FROM customers WHERE customer_id=100")
docker exec -i citus-coordinator psql -U postgres -d shardlab -q <<SQL
BEGIN;
UPDATE customers SET tier='SMOKE' WHERE customer_id=100;
UPDATE customers SET tier='SMOKE' WHERE customer_id=45000;
ROLLBACK;
SQL
after=$($C "SELECT tier FROM customers WHERE customer_id=100")
[ "$before" = "$after" ] && ok "ワーカをまたぐトランザクションのロールバックの原子性" || bad "ロールバック後に値が変わった"

echo; echo "通過 $PASS / 失敗 $FAIL"; exit $([ $FAIL -eq 0 ] && echo 0 || echo 1)
