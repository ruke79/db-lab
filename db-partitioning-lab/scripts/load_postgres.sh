#!/usr/bin/env bash
# ./data/orders_data.csv を 4 つのテーブル（baseline / range / hash / list）へ投入する
set -euo pipefail

CONTAINER="partlab-postgres"
DB="partlab"
USER="lab"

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

echo "[1/4] baseline テーブルへ COPY で投入中..."
docker exec -i "$CONTAINER" psql -U "$USER" -d "$DB" -c \
  "\\copy orders_baseline (id, customer_id, order_date, region, amount, status) FROM '/data/orders_data.csv' WITH (FORMAT csv)"

echo "[2/4] range パーティションのテーブルへ複写中..."
docker exec -i "$CONTAINER" psql -U "$USER" -d "$DB" -c \
  "INSERT INTO orders_range (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "[3/4] hash パーティションのテーブルへ複写中..."
docker exec -i "$CONTAINER" psql -U "$USER" -d "$DB" -c \
  "INSERT INTO orders_hash (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "[4/4] list パーティションのテーブルへ複写中...（region='UNKNOWN' のデータがあってもここは成功する。MySQL では失敗する）"
docker exec -i "$CONTAINER" psql -U "$USER" -d "$DB" -c \
  "INSERT INTO orders_list (id, customer_id, order_date, region, amount, status, created_at)
   SELECT id, customer_id, order_date, region, amount, status, created_at FROM orders_baseline;"

echo "完了。各テーブルの行数:"
docker exec -i "$CONTAINER" psql -U "$USER" -d "$DB" -c \
  "SELECT 'baseline' t, count(*) FROM orders_baseline
   UNION ALL SELECT 'range', count(*) FROM orders_range
   UNION ALL SELECT 'hash', count(*) FROM orders_hash
   UNION ALL SELECT 'list', count(*) FROM orders_list;"
