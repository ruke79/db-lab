#!/usr/bin/env bash
# Mastodon をローカルに立てて、Postgres のクエリログを有効にする。
#
# 目的は本番運用ではなく、「実際のクエリパターンを取り出すこと」である。
# 公式の docker-compose.yml（mastodon/mastodon、2026 年時点で v4.6.2）をそのまま使い、
# クエリをすべてログに残すよう postgres の設定だけを足す。
#
# 使い方:
#   ./setup_mastodon.sh              # clone + 起動 + ログ設定 + ウィザードの案内
#   ./setup_mastodon.sh --logging-only   # すでに動いているインスタンスにログ設定だけを入れる
set -euo pipefail
cd "$(dirname "$0")"

MASTODON_DIR="${MASTODON_DIR:-./mastodon-src}"
PG_CONTAINER="${PG_CONTAINER:-mastodon-src-db-1}"   # docker compose の既定の命名規則

enable_logging() {
  local c="$1"
  echo "[logging] enabling full query logging on Postgres (container: $c)"
  docker exec -i "$c" psql -U postgres -d mastodon_production -c "
    ALTER SYSTEM SET log_statement = 'all';
    ALTER SYSTEM SET log_min_duration_statement = 0;
    ALTER SYSTEM SET log_line_prefix = '%m [%p] ';
    SELECT pg_reload_conf();
  " || echo "  [warn] failed — check the container and database name (docker ps)"
  echo "  find the log file: docker exec $c sh -c 'find / -name postgresql-*.log 2>/dev/null | tail -3'"
  echo "  or, if it goes to stderr: docker logs $c 2>&1 | tail -100"
}

if [ "${1:-}" = "--logging-only" ]; then
  enable_logging "$PG_CONTAINER"
  exit 0
fi

echo "[1/4] cloning the Mastodon repository (if absent)"
if [ ! -d "$MASTODON_DIR" ]; then
  git clone --depth 1 https://github.com/mastodon/mastodon.git "$MASTODON_DIR"
else
  echo "  already there: $MASTODON_DIR"
fi
cd "$MASTODON_DIR"

echo "[2/4] writing a minimal .env.production (evaluation only, not for production)"
if [ ! -f .env.production ]; then
  cat > .env.production <<ENV
LOCAL_DOMAIN=localhost:3000
SECRET_KEY_BASE=$(openssl rand -hex 64)
OTP_SECRET=$(openssl rand -hex 64)
DB_HOST=db
DB_PORT=5432
DB_NAME=mastodon_production
DB_USER=postgres
DB_PASS=postgres
REDIS_HOST=redis
REDIS_PORT=6379
ENV
  echo "  written (shard-key evaluation only — e-mail, VAPID and other production values are omitted)"
fi

echo "[3/4] starting db, redis and web only (streaming and sidekiq are not needed here)"
docker compose up -d db redis
echo "  waiting for db and redis..."
sleep 5

echo "[4/4] creating the schema (rake db:setup, or a migration)"
docker compose run --rm web bundle exec rails db:setup 2>&1 | tail -20 || {
  echo "  [note] automatic schema creation failed; use the official wizard:"
  echo "    docker compose run --rm web bundle exec rake mastodon:setup"
}

PG_CONTAINER="$(docker compose ps -q db | xargs -I{} docker inspect --format '{{.Name}}' {} | tr -d '/')"
enable_logging "${PG_CONTAINER:-mastodon-src-db-1}"

echo
echo "done. next:"
echo "  1. docker compose up -d web  (or rails db:seed for sample data)"
echo "  2. generate traffic: ./generate_traffic.sh"
echo "  3. extract the log: docker exec <db container> cat <log file> > samples/mastodon_pg.log"
echo "  4. python3 extract_pg_queries.py --log samples/mastodon_pg.log --out out.jsonl --table statuses"
echo "  5. python3 ../scripts/analyze_shard_key.py --log out.jsonl --keys account_id,id --shards 8"
