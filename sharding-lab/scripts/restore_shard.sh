#!/usr/bin/env bash
# 単一シャードの復元。使い方: ./restore_shard.sh <バックアップディレクトリ> <シャード id>
# 例: ./restore_shard.sh backups/20260725-153000 shard2
set -euo pipefail
DIR="$1"; SH="$2"; C="shardlab-$SH"
[ -f "$DIR/$SH.sql.gz" ] || { echo "backup file not found: $DIR/$SH.sql.gz"; exit 1; }
echo "[restore] $SH <- $DIR ..."
gunzip -c "$DIR/$SH.sql.gz" | docker exec -i "$C" sh -c \
  "mysql -uroot -proot_password --init-command='SET SESSION sql_log_bin=0; RESET MASTER;' $SH" \
  2>/dev/null || gunzip -c "$DIR/$SH.sql.gz" | docker exec -i "$C" mysql -uroot -proot_password "$SH"
echo "[restore] done. see manifest.json for the GTID coordinates (needed to resume replication)"
echo "[note] only this shard went back in time. consistency with the GSI mapping (order_index) needs a separate check:"
echo "       python3 scripts/backfill_index.py  (rebuilds the mappings, idempotent)"
