#!/usr/bin/env bash
# リシャーディングが進む間ずっとトラフィックを流し、「本当に無停止か」を確かめる。
#
# リクエストごとに write-then-read を行う:
#   1) 注文を作り
#   2) 今作った注文をすぐに読み直して
#   3) 読めなければ失敗として数える
#
# これがリシャーディングでもっとも壊れやすい点だ。
# カットオーバの瞬間に読み取り先が変わるが、主シャードが読み取り先とずれていると
# 「今書いたデータが読めない」現象が起きる。
set -uo pipefail

BASE_URL="${BASE_URL:-http://localhost:8081}"   # 既定は Python アプリ
DURATION="${1:-60}"

echo "[traffic] running write-then-read against ${BASE_URL} for ${DURATION}s"
echo "[traffic] Ctrl+C to stop"

ok=0; fail=0; start=$(date +%s)

while [ $(( $(date +%s) - start )) -lt "$DURATION" ]; do
  cid=$(( (RANDOM % 50000) + 1 ))

  resp=$(curl -sf --max-time 5 -X POST "$BASE_URL/api/orders" \
      -H "Content-Type: application/json" \
      -d "{\"customerId\": $cid, \"orderDate\": \"2024-06-15\", \"region\": \"US\", \"amount\": 12.34, \"status\": \"PAID\"}") || {
    fail=$((fail+1)); echo "  [FAIL] write failed for customer_id=$cid"; continue
  }

  order_id=$(echo "$resp" | sed -n 's/.*"id"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p')

  # 今書いたものをすぐに読む
  if curl -sf --max-time 5 "$BASE_URL/api/orders/$order_id?customerId=$cid" > /dev/null; then
    ok=$((ok+1))
  else
    fail=$((fail+1))
    echo "  [FAIL] could not read back the order just written! order_id=$order_id customer_id=$cid"
    echo "         response: $resp"
  fi

  if (( (ok + fail) % 50 == 0 )); then
    echo "  progress: ok $ok / failed $fail"
  fi
done

echo
echo "[traffic] finished - ok $ok / failed $fail"
if [ "$fail" -eq 0 ]; then
  echo "[traffic] no downtime: write-then-read never broke, not once, during the resharding."
else
  echo "[traffic] there were failures. check the order of the state transitions."
  exit 1
fi
