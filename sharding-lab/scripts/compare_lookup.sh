#!/usr/bin/env bash
# 3 つの参照方式のコスト比較。
#
#   1. customer_id での参照（従来）      : 1 シャード
#   2. order_id での参照（GSI）          : 2 シャード（マッピング + 注文）
#   3. status での参照（scatter-gather） : 全シャード
#
# 各方式の応答時間を繰り返し測り、中央値を比べる。
# 要となる観察: シャードが増えると scatter-gather だけが遅くなり、GSI は常に 2 で一定だ。
#
# 前提条件:
#   - シャードの起動 + データのシード
#   - マッピングのバックフィル: python3 scripts/backfill_index.py
#   - Python アプリ :8081
#
# 使い方: ./scripts/compare_lookup.sh [繰り返し回数]
set -uo pipefail
cd "$(dirname "$0")/.."

BASE="${BASE_URL:-http://localhost:8081}"
N="${1:-50}"

# 応答時間の測定（ミリ秒）。curl の time_total を使う。
timed() {
  curl -sf -o /dev/null -w "%{time_total}" --max-time 10 "$1" 2>/dev/null || echo "999"
}

# 中央値の計算
median() {
  sort -n | awk '{a[NR]=$1} END{n=NR; if(n==0){print "N/A"} else if(n%2){print a[(n+1)/2]} else {print (a[n/2]+a[n/2+1])/2}}'
}

echo "[*] measuring each lookup style ${N} times (comparing medians)"
echo

# 有効な order_id を 1 つ確保する（customer 1 の注文一覧から）
sample_order=$(curl -sf "$BASE/api/orders/customer/1" 2>/dev/null | grep -o '"id":[0-9]*' | head -1 | grep -o '[0-9]*')
if [ -z "$sample_order" ]; then
  echo "warning: found no order for customer 1. try another customer, or check the seeding."
  sample_order=1
fi
echo "sample order_id = $sample_order"
echo

# 1. customer_id での参照（1 シャード）
echo -n "  1. by customer_id (1 shard)       : "
c_times=""
for _ in $(seq 1 "$N"); do
  cid=$(( (RANDOM % 50000) + 1 ))
  t=$(timed "$BASE/api/orders/customer/$cid")
  c_times+="$(echo "$t*1000" | bc -l 2>/dev/null || echo 0)"$'\n'
done
c_med=$(echo "$c_times" | median)
printf "median %.1f ms\n" "$c_med"

# 2. order_id での参照（GSI、2 シャード）
echo -n "  2. by order_id (GSI, 2 shards)    : "
o_times=""
for _ in $(seq 1 "$N"); do
  t=$(timed "$BASE/api/orders/by-order-id/$sample_order")
  o_times+="$(echo "$t*1000" | bc -l 2>/dev/null || echo 0)"$'\n'
done
o_med=$(echo "$o_times" | median)
printf "median %.1f ms\n" "$o_med"

# 3. status での参照（scatter-gather、全シャード）
echo -n "  3. by status (scatter, all shards): "
s_times=""
statuses=("PENDING" "PAID" "SHIPPED" "DELIVERED" "CANCELLED")
for _ in $(seq 1 "$N"); do
  st=${statuses[$((RANDOM % 5))]}
  t=$(timed "$BASE/api/orders/by-status/$st?limit=20")
  s_times+="$(echo "$t*1000" | bc -l 2>/dev/null || echo 0)"$'\n'
done
s_med=$(echo "$s_times" | median)
printf "median %.1f ms\n" "$s_med"

echo
echo "-- how to read this --"
echo "  the customer_id lookup is the fastest (1 shard)."
echo "  order_id (GSI) takes two round trips, but stays constant no matter how many shards there are."
echo "  scatter-gather is 4 shards today; it slows down linearly as shards are added."
echo
echo "  -> what the GSI buys: an order_id lookup costs 2 shards instead of scatter-gather over N."
echo "  -> what the GSI cannot do: a filter like status still cannot escape scatter-gather."
