#!/usr/bin/env bash
# 互いに異なる customer_id で注文を N 件作ってから、シャードごとの分散を確認する。
set -euo pipefail

BASE_URL="http://localhost:8080"
COUNT="${1:-2000}"

echo "[*] creating ${COUNT} orders with random customer_id values..."
for i in $(seq 1 "$COUNT"); do
  customer_id=$(( (RANDOM % 100000) + 1 ))
  curl -s -X POST "$BASE_URL/api/orders" \
    -H "Content-Type: application/json" \
    -d "{\"customerId\": $customer_id, \"orderDate\": \"2024-06-15\", \"region\": \"US\", \"amount\": 99.99, \"status\": \"PAID\"}" \
    > /dev/null
done

echo "[*] per-shard data distribution:"
curl -s "$BASE_URL/api/admin/distribution" | python3 -m json.tool

echo
echo "[*] ring info:"
curl -s "$BASE_URL/api/admin/ring" | python3 -m json.tool
