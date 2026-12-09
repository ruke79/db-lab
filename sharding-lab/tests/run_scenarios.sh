#!/usr/bin/env bash
# 障害シナリオの自動検証。
#
# 各シナリオは「何が起こるべきか」を断言（assert）する。
# 単に障害を起こしてみるのではなく、期待どおりに隔離・回復するかを検証する。
#
# 前提条件:
#   - シャード 4 台の起動 + データのシード
#   - Python アプリの実行（既定で :8081）
#   - 復旧ログのスキーマ適用: ./scripts/apply_repair_log_schema.sh
#
# 使い方:
#   ./tests/run_scenarios.sh            # すべて
#   ./tests/run_scenarios.sh F1         # 特定のシナリオだけ
set -uo pipefail
cd "$(dirname "$0")/.."

BASE_URL="${BASE_URL:-http://localhost:8081}"
CHAOS="./chaos/inject.sh"
ONLY="${1:-all}"

PASS=0; FAIL=0

# ---------- ヘルパ ---------- #
say()  { echo; echo "──────── $* ────────"; }
ok()   { echo "  [PASS] $*"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $*"; FAIL=$((FAIL+1)); }

# customer_id -> ルーティング先のシャード
shard_of() {
  curl -sf --max-time 5 "$BASE_URL/api/orders/customer/$1/shard" 2>/dev/null \
    | sed -n 's/.*"shardId"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
}

# 注文作成を試す -> 成功すれば 0
try_write() {
  curl -sf --max-time 8 -X POST "$BASE_URL/api/orders" \
    -H "Content-Type: application/json" \
    -d "{\"customerId\": $1, \"orderDate\": \"2024-06-15\", \"region\": \"US\", \"amount\": 1.00, \"status\": \"PAID\"}" \
    > /dev/null 2>&1
}

# 特定のシャードへルーティングされる customer_id を探す
find_customer_for() {
  local target="$1"
  for cid in $(seq 1 4000); do
    if [ "$(shard_of "$cid")" = "$target" ]; then echo "$cid"; return 0; fi
  done
  return 1
}

circuit_state() {
  curl -sf --max-time 5 "$BASE_URL/api/admin/circuits" 2>/dev/null \
    | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('$1',{}).get('state','NONE'))" 2>/dev/null \
    || echo "NONE"
}

health_degraded() {
  curl -sf --max-time 5 "$BASE_URL/actuator/health" 2>/dev/null \
    | python3 -c "import sys,json; print(json.load(sys.stdin).get('degraded'))" 2>/dev/null \
    || echo "unknown"
}

preflight() {
  if ! curl -sf --max-time 5 "$BASE_URL/actuator/health" > /dev/null 2>&1; then
    echo "cannot reach the app: $BASE_URL"
    echo "  cd python-app && uvicorn app.main:app --port 8081"
    exit 1
  fi
}

# ================================================================= #
# F1: 1 シャードを停止 -> 障害の隔離
# ================================================================= #
scenario_F1() {
  say "F1: failure isolation when one shard goes down (the core value of sharding)"

  local victim="shard2"
  local victim_cid other_cid
  victim_cid=$(find_customer_for "$victim") || { bad "F1: found no customer routed to $victim"; return; }
  other_cid=$(find_customer_for "shard0") || { bad "F1: found no customer routed to shard0"; return; }

  echo "  victim shard=$victim (customer $victim_cid) / healthy shard=shard0 (customer $other_cid)"

  $CHAOS kill "$victim" > /dev/null
  sleep 2

  if try_write "$victim_cid"; then
    bad "F1: a write to the dead shard succeeded (that should not happen)"
  else
    ok "F1: only the customer served by the dead shard failed"
  fi

  if try_write "$other_cid"; then
    ok "F1: customers on other shards are fine (the failure is isolated)"
  else
    bad "F1: a healthy shard failed too - the failure is spreading"
  fi

  local d; d=$(health_degraded)
  if [ "$d" = "True" ] || [ "$d" = "true" ]; then
    ok "F1: the health check reports degraded (not a whole-app DOWN)"
  else
    bad "F1: the health check did not report degraded (degraded=$d)"
  fi

  $CHAOS restore "$victim" > /dev/null
  sleep 5
}

# ================================================================= #
# F2: サーキットブレーカの開放
# ================================================================= #
scenario_F2() {
  say "F2: the circuit breaker opens after repeated failures (cutting off the spread)"

  local victim="shard3" cid
  cid=$(find_customer_for "$victim") || { bad "F2: found no customer for the target shard"; return; }

  $CHAOS kill "$victim" > /dev/null
  sleep 2

  echo "  accumulating failures..."
  for _ in $(seq 1 8); do try_write "$cid" > /dev/null 2>&1 || true; done

  local state; state=$(circuit_state "$victim")
  if [ "$state" = "OPEN" ] || [ "$state" = "HALF_OPEN" ]; then
    ok "F2: the circuit for $victim opened (state=$state) - later requests fail at once"
  else
    bad "F2: the circuit did not open (state=$state)"
  fi

  # サーキットが開いたあとは応答が速いはず（試行すらしないので）
  local t0 t1 elapsed
  t0=$(date +%s%N); try_write "$cid" > /dev/null 2>&1 || true; t1=$(date +%s%N)
  elapsed=$(( (t1 - t0) / 1000000 ))
  if [ "$elapsed" -lt 1000 ]; then
    ok "F2: fails immediately once the circuit is open (${elapsed}ms) - no worker is tied up"
  else
    bad "F2: still slow (${elapsed}ms) - the circuit does not seem to work"
  fi

  $CHAOS restore "$victim" > /dev/null
  sleep 5
}

# ================================================================= #
# R1: シャードが戻ったあとサーキットが自動で閉じる
# ================================================================= #
scenario_R1() {
  say "R1: the circuit recovers on its own once the shard is back"

  local victim="shard1" cid
  cid=$(find_customer_for "$victim") || { bad "R1: found no customer for the target shard"; return; }

  $CHAOS kill "$victim" > /dev/null
  sleep 2
  for _ in $(seq 1 8); do try_write "$cid" > /dev/null 2>&1 || true; done
  echo "  circuit state (during the failure): $(circuit_state "$victim")"

  $CHAOS restore "$victim" > /dev/null
  echo "  waiting for the shard to come back..."
  sleep 15   # the circuit open_duration (10s) + the time MySQL needs to start

  local recovered=0
  for _ in $(seq 1 10); do
    if try_write "$cid"; then recovered=1; break; fi
    sleep 2
  done

  if [ "$recovered" = "1" ]; then
    ok "R1: writes succeed once the shard is back (the circuit closed on its own, state=$(circuit_state "$victim"))"
  else
    bad "R1: the shard is back but writes keep failing"
  fi
}

# ================================================================= #
# F4: dual-write 中に副シャードが落ちる -> 復旧ログ
# ================================================================= #
scenario_F4() {
  say "F4: no data is lost when a secondary shard fails during dual-write"

  local state
  state=$(curl -sf "$BASE_URL/api/admin/migration" 2>/dev/null \
          | python3 -c "import sys,json; print(json.load(sys.stdin)['state'])" 2>/dev/null || echo "?")

  if [ "$state" != "DUAL_WRITE" ] && [ "$state" != "VERIFIED" ]; then
    echo "  [SKIP] not in the DUAL_WRITE state (current: $state)"
    echo "         run first: python3 -m resharding.cli begin-dual-write --add-shard shard4"
    return
  fi

  # dual-write の対象になる（= 移動する）顧客を探す
  local cid=""
  for c in $(seq 1 4000); do
    local n
    n=$(curl -sf --max-time 5 "$BASE_URL/api/orders/customer/$c/shard" 2>/dev/null \
        | python3 -c "import sys,json; print(len(json.load(sys.stdin)['writeShards']))" 2>/dev/null || echo 1)
    if [ "$n" = "2" ]; then cid="$c"; break; fi
  done
  [ -z "$cid" ] && { bad "F4: found no customer subject to dual-write"; return; }

  echo "  customer subject to dual-write: $cid"
  $CHAOS kill shard4 > /dev/null
  sleep 2

  if try_write "$cid"; then
    ok "F4: the write succeeds even with the secondary shard dead (availability kept)"
  else
    bad "F4: the secondary shard failure turned into a failed request"
  fi

  sleep 1
  local pend
  pend=$(curl -sf "$BASE_URL/api/admin/repairs" 2>/dev/null \
         | python3 -c "import sys,json; d=json.load(sys.stdin); print(sum(v for v in d.values() if isinstance(v,int)))" 2>/dev/null || echo 0)
  if [ "${pend:-0}" -gt 0 ]; then
    ok "F4: ${pend} entries landed in the repair log (recoverable later)"
  else
    bad "F4: the repair log is empty - data could be lost"
  fi

  $CHAOS restore shard4 > /dev/null
  sleep 12

  echo "  running the repair..."
  if python3 -m resharding.cli repair 2>&1 | tail -5; then
    local after
    after=$(curl -sf "$BASE_URL/api/admin/repairs" 2>/dev/null \
            | python3 -c "import sys,json; d=json.load(sys.stdin); print(sum(v for v in d.values() if isinstance(v,int)))" 2>/dev/null || echo -1)
    if [ "${after:-1}" = "0" ]; then
      ok "F4: repair finished (0 pending) - eventual consistency restored"
    else
      bad "F4: ${after} entries remain after the repair"
    fi
  fi
}

# ================================================================= #
preflight
echo "starting the failure scenario checks (target: $BASE_URL)"

case "$ONLY" in
  all) scenario_F1; scenario_F2; scenario_R1; scenario_F4 ;;
  F1)  scenario_F1 ;;
  F2)  scenario_F2 ;;
  R1)  scenario_R1 ;;
  F4)  scenario_F4 ;;
  *)   echo "unknown scenario: $ONLY (all|F1|F2|R1|F4)"; exit 1 ;;
esac

echo
echo "════════════════════════════════════════"
echo "  passed $PASS / failed $FAIL"
echo "════════════════════════════════════════"
$CHAOS restore-all > /dev/null 2>&1 || true
[ "$FAIL" -eq 0 ]
