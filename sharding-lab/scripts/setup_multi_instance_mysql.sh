#!/usr/bin/env bash
# 1 台のマシンに mysqld インスタンスを N 個 — 「本物の複数サーバ」の性質を検証するため。
#
# 単一サーバ 4-DB（setup_local_mysql.sh）との違い:
#   ここではインスタンスごとに独立した datadir・ポート・server-id・GTID を持つ。
#   → シャードごとの GTID の進行、インスタンス個別の kill、複数インスタンスの同時
#     スナップショットを実際に検証できる（物理サーバ 2 台なしで）。
#
# 物理 2 台が「本当に」必要なのは、ネットワーク自体が試験の対象であるときだけだ:
#   本物のネットワーク断・遅延、k3s の複数ノード、負荷生成器の分離。
#
# 使い方: sudo ./setup_multi_instance_mysql.sh [インスタンス数=4] [開始ポート=13307]
#
# 開始ポートの既定値 13307 は docker-compose-shards.yml が公開するポートと同じ。
# おかげで docker で起動してもここで起動しても config/shards.yml をそのまま使える。
# （ただし multi-instance は root パスワードが空なので SHARD_PASSWORD= を付けて実行する）
set -euo pipefail
N="${1:-4}"; BASE_PORT="${2:-13307}"
BASE_DIR=/var/lib/mysql-multi

command -v mysqld >/dev/null || { echo "mysqld not found - run setup_local_mysql.sh first"; exit 1; }
mkdir -p /var/run/mysqld "$BASE_DIR" && chown mysql /var/run/mysqld "$BASE_DIR" || true

for i in $(seq 1 "$N"); do
  port=$((BASE_PORT + i - 1))
  dd="$BASE_DIR/inst$i"
  sock="/var/run/mysqld/multi$i.sock"
  if [ ! -d "$dd" ]; then
    echo "[inst$i] initializing (datadir=$dd)"
    mysqld --initialize-insecure --datadir="$dd" --user=mysql
  fi
  if ! mysqladmin -uroot -h127.0.0.1 -P"$port" ping >/dev/null 2>&1; then
    echo "[inst$i] starting (port=$port, server-id=$((100+i)))"
    mysqld --daemonize --user=mysql --datadir="$dd" --port="$port" \
      --socket="$sock" --pid-file="/var/run/mysqld/multi$i.pid" \
      --server-id=$((100+i)) --gtid-mode=ON --enforce-gtid-consistency=ON \
      --log-bin="$dd/binlog" --log-error="$dd/err.log" --mysqlx=OFF
  fi
done
sleep 2
echo
echo "instance status (each has its own server_uuid = a genuinely separate server):"
for i in $(seq 1 "$N"); do
  port=$((BASE_PORT + i - 1))
  mysql -uroot -h127.0.0.1 -P"$port" -N \
    -e "SELECT CONCAT('  inst$i :$port  uuid=', LEFT(@@server_uuid,13), '  gtid=', IFNULL(NULLIF(@@global.gtid_executed,''),'(empty)'))" 2>/dev/null \
    || echo "  inst$i :$port  failed to start - see $BASE_DIR/inst$i/err.log"
done
echo
echo "to stop: sudo pkill -f 'datadir=$BASE_DIR' / killing one instance injects a per-shard failure"
echo "config/shards.yml already defaults to 127.0.0.1:$BASE_PORT.., so no extra configuration is needed."
echo "only the password is empty, so run apps and tools with SHARD_PASSWORD=."
