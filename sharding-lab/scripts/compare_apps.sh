#!/usr/bin/env bash
# 3 つのアプリをすべて起動した状態で、同じ customer_id が 3 つのアプリすべてで
# 同じシャードへルーティングされるかをランタイムに確認する。
#
# 前提条件:
#   - docker compose -f docker-compose-shards.yml up -d
#   - Spring  : localhost:8080
#   - Python  : localhost:8081
#   - Node    : localhost:8082
set -uo pipefail

SPRING="http://localhost:8080"
PYTHON="http://localhost:8081"
NODE="http://localhost:8082"
SAMPLES="${1:-50}"

extract_shard() {
  # {"customerId":123,"shardId":"shard2"} から shardId の値だけを取り出す
  sed -n 's/.*"shardId"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
}

echo "[*] comparing the routing results of the 3 apps over ${SAMPLES} customer_id values..."
mismatch=0
checked=0

for i in $(seq 1 "$SAMPLES"); do
  cid=$(( (RANDOM % 100000) + 1 ))

  s=$(curl -sf --max-time 5 "$SPRING/api/orders/customer/$cid/shard" | extract_shard) || s="ERR"
  p=$(curl -sf --max-time 5 "$PYTHON/api/orders/customer/$cid/shard" | extract_shard) || p="ERR"
  n=$(curl -sf --max-time 5 "$NODE/api/orders/customer/$cid/shard" | extract_shard) || n="ERR"

  if [ "$s" = "ERR" ] || [ "$p" = "ERR" ] || [ "$n" = "ERR" ]; then
    echo "  [SKIP] no response for customer_id=$cid (spring=$s python=$p node=$n) - check that all three apps are up"
    continue
  fi

  checked=$((checked + 1))
  if [ "$s" != "$p" ] || [ "$s" != "$n" ]; then
    echo "  [MISMATCH] customer_id=$cid spring=$s python=$p node=$n"
    mismatch=$((mismatch + 1))
  fi
done

echo
if [ "$checked" -eq 0 ]; then
  echo "[!] no samples were compared. check that all three apps are running."
  exit 1
fi

if [ "$mismatch" -eq 0 ]; then
  echo "[OK] all ${checked} samples routed identically in the three apps."
else
  echo "[FAIL] ${mismatch} of ${checked} samples disagreed."
  exit 1
fi

echo
echo "[*] per-shard distribution as each app reports it (they should match - they look at the same databases):"
for name in spring python node; do
  case $name in
    spring) url=$SPRING ;;
    python) url=$PYTHON ;;
    node)   url=$NODE ;;
  esac
  printf "  %-7s " "$name"
  curl -sf --max-time 5 "$url/api/admin/distribution" || echo "(no response)"
  echo
done
