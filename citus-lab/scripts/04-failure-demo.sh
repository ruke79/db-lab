#!/usr/bin/env bash
# Citus のワーカが落ちたときの動きの観察。
#
# 重要: Citus のオープンソース版の既定では、各シャードはワーカ 1 台にしかない
#       （replication factor 1）。つまりワーカが死ぬと、そのワーカのシャードには
#       アクセスできない。sharding-lab の「シャードが死ぬと読みも失敗する」と同じ状況だ。
#       高可用性が欲しいなら別の構成（streaming replication + 自動フェイルオーバー）が要る。
set -uo pipefail
cd "$(dirname "$0")/.."

COORD="citus-coordinator"
PSQL="psql -U postgres -d shardlab"

echo "── 正常な状態: 全件の集計 ──"
docker exec -i "$COORD" $PSQL -c "SELECT count(*) FROM orders;" 2>&1 | sed 's/^/  /'

echo
echo "[chaos] worker2 を停止..."
docker stop citus-worker2 >/dev/null

sleep 3
echo
echo "── worker2 が落ちた状態: 同じクエリ ──"
echo "  worker2 のシャードに触るクエリは失敗する:"
docker exec -i "$COORD" $PSQL -c "SELECT count(*) FROM orders;" 2>&1 | sed 's/^/  /' | head -5

echo
echo "── ただし worker2 にいない顧客の照会は、まだ成功しうる ──"
echo "  （その顧客のシャードが生きているワーカにあるなら）"
docker exec -i "$COORD" $PSQL -c "SELECT name, tier FROM customers WHERE customer_id = 1;" 2>&1 | sed 's/^/  /' | head -5

echo
echo "[recover] worker2 の復旧..."
docker start citus-worker2 >/dev/null
echo "  ワーカが起き直るまで待つ..."
until docker exec citus-worker2 pg_isready -U postgres -d shardlab >/dev/null 2>&1; do sleep 2; done
sleep 3

echo "── 復旧後: 全件の集計がまた成功する ──"
docker exec -i "$COORD" $PSQL -c "SELECT count(*) FROM orders;" 2>&1 | sed 's/^/  /'

echo
echo "教訓: Citus のオープンソース版の既定ではシャードの複製がない（RF=1）。"
echo "     「分散」と「高可用性」は別の問題だ。"
echo "     HA が欲しければワーカごとに streaming replica を置き、フェイルオーバーを組む。"
