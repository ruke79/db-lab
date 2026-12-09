#!/usr/bin/env bash
# リシャーディングの全過程を順に実行する。
#
# 各段の間で止まるので、別のターミナルからアプリへトラフィックを流しながら
# 「本当に無停止か」を自分で確かめられる。
#
# 前提条件:
#   docker compose -f docker-compose-shards.yml up -d
#   docker compose -f docker-compose-shard4.yml up -d
#   python3 scripts/seed_shards.py
set -euo pipefail

cd "$(dirname "$0")/.."

pause() {
  echo
  echo "────────────────────────────────────────────────────────"
  echo "next step: $1"
  echo "now try sending traffic from another terminal:"
  echo "  ./scripts/traffic.sh"
  echo "────────────────────────────────────────────────────────"
  read -r -p "press enter to continue (Ctrl+C to stop)... " _
}

echo "=== 0. current state ==="
python3 -m resharding.cli status

echo
echo "=== 1. review the migration plan (nothing is changed yet) ==="
python3 -m resharding.cli begin-dual-write --add-shard shard4
python3 -m resharding.cli plan

pause "backfill - copy the historical data to shard4"
echo "=== 2. backfill ==="
python3 -m resharding.cli backfill

pause "verify - check whether cutover is allowed"
echo "=== 3. verify ==="
python3 -m resharding.cli verify

pause "cutover - switch reads to the new ring (rollback is still possible here)"
echo "=== 4. cutover ==="
python3 -m resharding.cli cutover
python3 -m resharding.cli status

pause "complete - stop writing to v1 (after this a simple rollback is no longer possible)"
echo "=== 5. complete ==="
python3 -m resharding.cli complete

pause "cleanup - delete the rows left at their old locations"
echo "=== 6. cleanup ==="
python3 -m resharding.cli cleanup --yes

echo
echo "=== final state ==="
python3 -m resharding.cli status
echo
echo "resharding done. shard4 has formally joined the ring."
