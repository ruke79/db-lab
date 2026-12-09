#!/usr/bin/env bash
# シャードごとのバックアップ。各シャードは --single-transaction で「シャード内」の一貫スナップショット + GTID 座標を記録する。
#
# ⚠ 限界（重要）: シャード「間」のグローバルに一貫したスナップショットではない。各シャードの
#   ダンプ時点が微妙に異なる。グローバルな一貫性が必要なら (a) 書き込みを一時停止してから
#   バックアップする、(b) GTID 座標で復元したあと整合を検証する。
#   詳細: HARDENING.md の「バックアップ」の節。
set -euo pipefail
cd "$(dirname "$0")/.."
OUT="backups/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$OUT"
SHARDS=$(python3 -c "
import json;s=json.load(open('config/migration_state.json'))
r=s.get('ring_v2') or s['ring_v1'];print(' '.join(r['shards']))" 2>/dev/null || echo "shard0 shard1 shard2 shard3")

manifest="$OUT/manifest.json"; echo '{' > "$manifest"; first=1
for sh in $SHARDS; do
  c="shardlab-$sh"
  echo "[backup] $sh ..."
  ts=$(date -Iseconds)
  docker exec "$c" sh -c \
    "mysqldump -uroot -proot_password --single-transaction --set-gtid-purged=ON --triggers --routines $sh" \
    | gzip > "$OUT/$sh.sql.gz"
  gtid=$(docker exec "$c" mysql -uroot -proot_password -N -e "SELECT @@global.gtid_executed" | tr -d '\n')
  [ $first -eq 0 ] && echo ',' >> "$manifest"; first=0
  printf '  "%s": {"file": "%s.sql.gz", "dumped_at": "%s", "gtid_executed": "%s"}' \
    "$sh" "$sh" "$ts" "$gtid" >> "$manifest"
done
echo -e '\n}' >> "$manifest"
echo "[backup] done: $OUT (per-shard GTID coordinates are in manifest.json)"
