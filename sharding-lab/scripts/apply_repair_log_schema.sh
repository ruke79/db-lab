#!/usr/bin/env bash
# すでに起動しているシャードへ復旧ログのテーブルを適用する。
# （docker-entrypoint-initdb.d は初回起動時だけ走るので、既存のコンテナには手で適用する必要がある）
# CREATE TABLE IF NOT EXISTS なので、何度実行しても安全。
set -euo pipefail
cd "$(dirname "$0")/.."

SQL_FILES="mysql-shards/init/02_repair_log.sql mysql-shards/init/03_order_index.sql"

for entry in "shardlab-shard0:shard0" "shardlab-shard1:shard1" \
             "shardlab-shard2:shard2" "shardlab-shard3:shard3" \
             "shardlab-shard4:shard4"; do
  container="${entry%%:*}"
  db="${entry##*:}"

  if ! docker ps --format '{{.Names}}' | grep -qx "$container"; then
    echo "  [skip] $container is not running"
    continue
  fi

  for sqlf in $SQL_FILES; do
    docker exec -i "$container" mysql -uroot -proot_password "$db" < "$sqlf"
  done
  echo "  [ok] $container ($db)"
done

echo "repair log schema applied."
