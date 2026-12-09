#!/usr/bin/env bash
# 障害注入ツール。
#
# 使い方:
#   ./chaos/inject.sh kill shard2        # コンテナを停止する（きれいな死）
#   ./chaos/inject.sh freeze shard2      # プロセスを止める（応答なし — より危険）
#   ./chaos/inject.sh partition shard2   # ネットワークから切り離す
#   ./chaos/inject.sh restore shard2     # 上の 3 つすべてから復旧する
#   ./chaos/inject.sh status             # 全シャードの状態
#
# 3 つの障害の型が違う理由:
#   kill      : コネクションが即座に拒否される（connection refused）。アプリが早く気づく。
#   freeze    : TCP 接続はできるのに応答がない。タイムアウトまで待つことになるので
#               **もっとも危険だ。** サーキットブレーカが本当に必要な理由がこれだ。
#   partition : パケットが消える。freeze に似ているが、接続の確立から阻まれる。
set -euo pipefail

CMD="${1:-status}"
SHARD="${2:-}"

container_of() {
  echo "shardlab-$1"
}

network_of() {
  # compose プロジェクトのネットワーク名を自動で探す
  docker inspect "$(container_of "$1")" \
    --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}' 2>/dev/null | head -1
}

require_shard() {
  if [ -z "$SHARD" ]; then
    echo "a shard id is required, e.g. $0 $CMD shard2" >&2
    exit 1
  fi
  if ! docker inspect "$(container_of "$SHARD")" > /dev/null 2>&1; then
    echo "container not found: $(container_of "$SHARD")" >&2
    exit 1
  fi
}

case "$CMD" in
  kill)
    require_shard
    docker stop "$(container_of "$SHARD")" > /dev/null
    echo "[chaos] $SHARD stopped (connection refused - the app notices at once)"
    ;;

  freeze)
    require_shard
    docker pause "$(container_of "$SHARD")" > /dev/null
    echo "[chaos] $SHARD frozen (no response - callers wait until the timeout)"
    echo "[chaos] without a circuit breaker, this failure spreads to everything."
    ;;

  partition)
    require_shard
    net=$(network_of "$SHARD")
    if [ -z "$net" ]; then
      echo "network not found." >&2; exit 1
    fi
    docker network disconnect "$net" "$(container_of "$SHARD")" > /dev/null
    echo "[chaos] $SHARD disconnected from the network (network=$net)"
    echo "[chaos] to restore: $0 restore $SHARD"
    ;;

  restore)
    require_shard
    c=$(container_of "$SHARD")
    # どの障害だったか分からないので、3 つすべてを試す
    docker unpause "$c" > /dev/null 2>&1 && echo "[chaos] $SHARD unfrozen" || true
    docker start "$c" > /dev/null 2>&1 && echo "[chaos] $SHARD started" || true
    for net in $(docker network ls --format '{{.Name}}' | grep -i shard || true); do
      docker network connect "$net" "$c" > /dev/null 2>&1 && \
        echo "[chaos] $SHARD reconnected to the network ($net)" || true
    done
    echo "[chaos] $SHARD restored"
    ;;

  restore-all)
    for s in shard0 shard1 shard2 shard3 shard4; do
      c=$(container_of "$s")
      docker inspect "$c" > /dev/null 2>&1 || continue
      docker unpause "$c" > /dev/null 2>&1 || true
      docker start "$c" > /dev/null 2>&1 || true
    done
    echo "[chaos] attempted to restore every shard"
    ;;

  status)
    printf "%-10s %-12s %s\n" "shard" "state" "container"
    printf "%-10s %-12s %s\n" "----" "----" "--------"
    for s in shard0 shard1 shard2 shard3 shard4; do
      c=$(container_of "$s")
      if ! docker inspect "$c" > /dev/null 2>&1; then
        printf "%-10s %-12s %s\n" "$s" "absent" "-"
        continue
      fi
      state=$(docker inspect "$c" --format '{{.State.Status}}')
      printf "%-10s %-12s %s\n" "$s" "$state" "$c"
    done
    ;;

  *)
    echo "unknown command: $CMD" >&2
    echo "usage: $0 {kill|freeze|partition|restore|restore-all|status} [shard]" >&2
    exit 1
    ;;
esac
