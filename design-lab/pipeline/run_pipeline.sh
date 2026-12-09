#!/usr/bin/env bash
# パイプライン全体のオーケストレータ。
#
#   Postgres のクエリログ → パース（extract_pg_queries.py）→ シャードキー評価（analyze_shard_key.py）
#
# 二つのモード:
#   --dry-run : Docker なしで、合成ログ（samples/mastodon_pg.log）でパイプラインをすぐ試す
#               「この道具が何を出すのか」を先に見たいときは、ここから始める
#   （既定）  : 実際の Mastodon を用意し、トラフィック→抽出→分析まで通して実行する
#
# 使い方:
#   ./run_pipeline.sh --dry-run
#   ./run_pipeline.sh --table statuses --keys account_id,id --shards 8
set -euo pipefail
cd "$(dirname "$0")"

TABLE="statuses"
KEYS="account_id,id"
SHARDS=8
DRY_RUN=0
LOG_FILE="samples/mastodon_pg.log"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --table) TABLE="$2"; shift 2 ;;
    --keys) KEYS="$2"; shift 2 ;;
    --shards) SHARDS="$2"; shift 2 ;;
    --log) LOG_FILE="$2"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
done

echo "═══════════════════════════════════════════════════════"
echo "  service evaluation pipeline"
echo "═══════════════════════════════════════════════════════"

if [ "$DRY_RUN" -eq 1 ]; then
  echo
  echo "[dry-run] running the pipeline on a synthetic log, without Docker."
  if [ ! -f "$LOG_FILE" ]; then
    echo "  no synthetic log; create one with samples/generate_sample_log.py"
    exit 1
  fi
  echo "  log: $LOG_FILE (synthetic — not real Mastodon queries)"
else
  echo
  echo "[live] Mastodon must already be running with query logging enabled."
  echo "  not done yet? run ./setup_mastodon.sh first"
  read -p "  continue? (yes/no) " ans
  [ "$ans" != "yes" ] && exit 0

  echo
  echo "[1/3] collecting the Postgres log"
  MASTODON_DIR="${MASTODON_DIR:-./mastodon-src}"
  (cd "$MASTODON_DIR" && docker compose logs db --no-color) > "$LOG_FILE" 2>/dev/null || {
    echo "  docker compose logs did not give it; point at the log file inside the container:"
    echo "    docker exec <db container> cat <logfile> > $LOG_FILE"
    exit 1
  }
  echo "  saved: $LOG_FILE ($(wc -l < "$LOG_FILE") lines)"
fi

echo
echo "[2/3] parsing the query log (table: $TABLE)"
mkdir -p results
python3 extract_pg_queries.py --log "$LOG_FILE" --out "results/${TABLE}.jsonl" --table "$TABLE"

echo
echo "[3/3] evaluating shard key candidates (keys: $KEYS, shards: $SHARDS)"
echo "───────────────────────────────────────────────────────"
python3 ../scripts/analyze_shard_key.py --log "results/${TABLE}.jsonl" --keys "$KEYS" --shards "$SHARDS"

echo
echo "═══════════════════════════════════════════════════════"
echo "copy the result into 'Step 2: quantitative evaluation' in worksheet/EVALUATION_WORKSHEET.md"
echo "═══════════════════════════════════════════════════════"
