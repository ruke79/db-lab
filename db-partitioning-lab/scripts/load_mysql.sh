#!/usr/bin/env bash
# ./data/orders_data.csv を 4 つのテーブル（baseline / range / hash / list）へ投入する
# LOAD DATA INFILE は FILE 権限が要るので root で実行する
set -euo pipefail

CONTAINER="partlab-mysql"
DB="partlab"

# ── 事前の点検 ─────────────────────────────────────────────────
# データを作らずにこのスクリプトを走らせるのがよくある詰まり方なので、
# DB が出す不親切なメッセージではなく、何をすればよいかを出す。
LAB_DIR="$(cd "$(dirname "$0")/.." && pwd)"
CSV="$LAB_DIR/data/orders_data.csv"

if [ ! -f "$CSV" ]; then
  echo "エラー: $CSV がありません。" >&2
  echo >&2
  echo "  先にデータを作ってください（既定で 500 万行、1〜2 分）:" >&2
  echo "    python3 scripts/generate_data.py" >&2
  echo >&2
  echo "  行数を減らすなら:  ROWS=1000000 python3 scripts/generate_data.py" >&2
  exit 1
fi

if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
  echo "エラー: コンテナ '$CONTAINER' が動いていません。" >&2
  echo "  先に起動してください:  docker compose up -d" >&2
  echo "  状態の確認:            docker compose ps" >&2
  exit 1
fi
# ────────────────────────────────────────────────────────────────

# ── 大量投入のためのセッション設定 ───────────────────────────────
# InnoDB は PostgreSQL の COPY よりバルク投入が遅い。二次索引 3 つを
# 行ごとに更新するランダム I/O が支配的で、バッファプールが小さいとさらに悪くなる。
# 下は、メモリを増やさずに削れる費用だ:
#   sql_log_bin=0        投入したデータをバイナリログにもう一度書かない（実習なので安全）
#   unique_checks=0      一意性の検査を遅らせる — 合成データなので重複がない
#   foreign_key_checks=0 FK はない
# docker exec ごとに新しい接続なので、毎回付ける。
BULK="SET SESSION sql_log_bin=0, unique_checks=0, foreign_key_checks=0;"

echo "  （バッファプール: $(docker exec "$CONTAINER" mysql -uroot -proot_password -N -B \
     -e "SELECT ROUND(@@innodb_buffer_pool_size/1024/1024)" 2>/dev/null || echo '?')MB"\
     "— 2,000 万行を超えるなら PARTLAB_MYSQL_BUFFER_POOL を 2G 以上に上げてください）"
# ────────────────────────────────────────────────────────────────

echo "[1/4] baseline テーブルへ LOAD DATA INFILE で投入中..."
docker exec -i "$CONTAINER" mysql -uroot -proot_password "$DB" -e "
$BULK
LOAD DATA INFILE '/data/orders_data.csv'
INTO TABLE orders_baseline
FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '\"'
LINES TERMINATED BY '\n'
(id, customer_id, order_date, region, amount, status);
"

echo "[2/4] range パーティションのテーブルへ複写中..."
docker exec -i "$CONTAINER" mysql -uroot -proot_password "$DB" -e \
  "$BULK
   INSERT INTO orders_range (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "[3/4] hash パーティションのテーブルへ複写中..."
docker exec -i "$CONTAINER" mysql -uroot -proot_password "$DB" -e \
  "$BULK
   INSERT INTO orders_hash (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "[4/4] list パーティションのテーブルへ複写中..."
echo "  （INCLUDE_UNKNOWN_REGION=1 でデータを作ったなら、ここでエラーになるのが正しい動きです:"
echo "   MySQL の LIST パーティショニングには、PostgreSQL と違って残りの値を受ける DEFAULT パーティションがありません。）"
docker exec -i "$CONTAINER" mysql -uroot -proot_password "$DB" -e \
  "$BULK
   INSERT INTO orders_list (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "完了。各テーブルの行数:"
docker exec -i "$CONTAINER" mysql -uroot -proot_password "$DB" -e "
SELECT 'baseline' t, count(*) c FROM orders_baseline
UNION ALL SELECT 'range', count(*) FROM orders_range
UNION ALL SELECT 'hash', count(*) FROM orders_hash
UNION ALL SELECT 'list', count(*) FROM orders_list;
"
