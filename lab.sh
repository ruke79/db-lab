#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  db-lab のオーケストレータ
#  どのラボを起動するか、起動したあと何をするか、いま何が動いているか。
# ═══════════════════════════════════════════════════════════════════
#
# なぜ必要か: ラボごとに必要なコンテナもポートも次の一手も違う。起動したまま
# 次の手順を思い出せないのが一番よくある詰まり方なので、各 README に散っている
# 「次にやること」をここに集めてある。
#
# 使い方:
#   ./lab.sh doctor             # この機械で何ができるかの診断
#   ./lab.sh list               # ラボの一覧
#   ./lab.sh up <ラボ>          # 起動
#   ./lab.sh next <ラボ>        # そのラボで次にやること（up のあと自動でも出る）
#   ./lab.sh down <ラボ>        # 停止
#   ./lab.sh status             # 全体の状態 + 資源の使用量
#   ./lab.sh ports              # ポート衝突の点検（規約: PORTS.md）
#   ./lab.sh watch              # 資源の使用量を実時間で監視
#   ./lab.sh down-all           # 全部停止
set -uo pipefail
cd "$(dirname "$0")"

C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'
C_BLU=$'\033[34m'; C_DIM=$'\033[2m'; C_RST=$'\033[0m'; C_BLD=$'\033[1m'

# ラボの定義: 名前|ディレクトリ|compose ファイル|推定メモリ MB|説明
LABS="
partitioning|db-partitioning-lab|docker-compose.yml|600|Range / Hash / List のパーティショニングの比較（MySQL + PostgreSQL）
sharding|sharding-lab|docker-compose-shards.yml|2000|アプリケーションレベルのシャーディング（MySQL 4 台 + アプリ 3 つ）
shard4|sharding-lab|docker-compose-shard4.yml|500|リシャーディングで増設する 5 つめのシャード
scale|scale-lab|docker-compose.yml|1200|大規模データの計測（MySQL + PostgreSQL）
citus|citus-lab|docker-compose.yml|1200|分散 PostgreSQL（コーディネータ + ワーカ 3 台）
"

# ═══════════════════════════════════════════════════════════════════
cmd_doctor() {
  echo "${C_BLD}環境の診断 — この機械で何ができるか${C_RST}"
  echo

  local arch os cores mem_gb disk_gb
  arch="$(uname -m)"; os="$(uname -s)"
  cores="$(nproc 2>/dev/null || sysctl -n hw.ncpu 2>/dev/null || echo '?')"
  if [ "$os" = "Darwin" ]; then
    mem_gb=$(( $(sysctl -n hw.memsize) / 1024 / 1024 / 1024 ))
  else
    mem_gb=$(( $(grep MemTotal /proc/meminfo | awk '{print $2}') / 1024 / 1024 ))
  fi
  disk_gb=$(df -BG . | tail -1 | awk '{print $4}' | tr -dc '0-9')

  echo "  OS / アーキテクチャ : $os / $arch"
  echo "  CPU コア            : $cores"
  echo "  メモリ              : ${mem_gb}GB"
  echo "  空きディスク        : ${disk_gb}GB"
  echo

  echo "${C_BLD}必要な道具${C_RST}"
  local ok_all=1
  check() {
    local cmd="$1" purpose="$2" required="${3:-no}"
    if command -v "$cmd" >/dev/null 2>&1; then
      printf "  ${C_GRN}✓${C_RST} %-10s %s\n" "$cmd" "$purpose"
    else
      printf "  ${C_RED}✗${C_RST} %-10s %s\n" "$cmd" "$purpose"
      [ "$required" = "yes" ] && ok_all=0
    fi
  }
  check docker  "コンテナ（sharding-lab / scale-lab の土台）" yes
  check python3 "スクリプトのほとんど" yes
  check node    "Node アプリとそのテスト"
  check mvn     "Spring アプリのビルド"
  check dmsetup "scale-lab のディスク障害の注入"
  check losetup "scale-lab 専用の loop ディスク"
  check git     "design-lab の Mastodon の取得"
  echo

  echo "${C_BLD}判定${C_RST}"
  [ "$mem_gb" -ge 8 ] \
    && echo "  ${C_GRN}✓${C_RST} メモリは足りる（sharding-lab と scale-lab を同時に起動できる）" \
    || echo "  ${C_YEL}!${C_RST} メモリ ${mem_gb}GB — ラボは順番に起動するほうが安全"
  [ "$cores" != "?" ] && [ "$cores" -ge 4 ] \
    && echo "  ${C_GRN}✓${C_RST} コアは足りる" \
    || echo "  ${C_YEL}!${C_RST} コア ${cores}個 — 計測中はほかの作業を止める（CPU の競合が数値を汚す）"
  [ "$disk_gb" -ge 50 ] \
    && echo "  ${C_GRN}✓${C_RST} ディスクは足りる（scale-lab は 1 億行で約 17GB）" \
    || echo "  ${C_YEL}!${C_RST} ディスク ${disk_gb}GB — scale-lab は 1,000 万行くらいに抑える"

  if [ "$arch" = "arm64" ] || [ "$arch" = "aarch64" ]; then
    echo "  ${C_YEL}!${C_RST} arm64: Mastodon の公式イメージは arm64 を対象にしていない。"
    echo "      → design-lab の pipeline は x86 の機械で動かすほうが早い"
  fi
  if [ "$os" = "Darwin" ]; then
    echo "  ${C_YEL}!${C_RST} macOS: dmsetup / losetup がないので scale-lab の障害注入は Linux で。"
    echo "      → 計測そのもの（generate / measure / compare / tuning_ab）は動く"
    echo "  ${C_YEL}!${C_RST} Docker Desktop のメモリ上限を Settings で上げておくこと。"
  fi
  [ "$ok_all" -eq 0 ] && echo && echo "  ${C_RED}必要な道具が足りません。先に入れてください。${C_RST}"

  echo
  cmd_ports
}

# ═══════════════════════════════════════════════════════════════════
lab_field() { echo "$LABS" | grep "^$1|" | cut -d'|' -f"$2"; }

cmd_up() {
  local name="${1:-}"
  [ -z "$name" ] && { echo "ラボの名前が必要です。./lab.sh list で確認してください"; exit 1; }
  local dir compose mem
  dir="$(lab_field "$name" 2)"; compose="$(lab_field "$name" 3)"; mem="$(lab_field "$name" 4)"
  [ -z "$dir" ] && { echo "知らないラボ: $name"; exit 1; }

  echo "${C_BLU}[up]${C_RST} $name（推定メモリ ${mem}MB）"
  (cd "$dir" && docker compose -f "$compose" up -d) || exit 1
  echo "  起動しました。"
  echo
  cmd_next "$name"
}

# 起動したあと何をするか。各フォルダの README に散っているものをここに集める。
cmd_next() {
  local name="${1:-}"
  if [ -z "$name" ]; then
    echo "使い方: ./lab.sh next <ラボ>"
    echo
    echo "  コンテナのラボ   : partitioning  sharding  shard4  scale  citus"
    echo "  コンテナ不要     : design"
    return 1
  fi

  case "$name" in
    partitioning|sharding|shard4|scale|citus|design) ;;
    *)
      echo "知らないラボ: $name" >&2
      echo "  ./lab.sh next （引数なし）で一覧が出ます。" >&2
      return 1
    ;;
  esac

  echo "${C_BLD}[$name] 次にやること${C_RST}"
  echo
  case "$name" in
    partitioning) cat <<'STEPS'
  cd db-partitioning-lab

  1) データを作る — 飛ばすと 2) が失敗する（既定で 500 万行、1〜2 分）
       python3 scripts/generate_data.py
       ROWS=1000000 python3 scripts/generate_data.py     # 軽く
  2) 投入
       ./scripts/load_postgres.sh
       ./scripts/load_mysql.sh
  3) ベンチマーク
       pip install -r scripts/requirements.txt --break-system-packages
       python3 scripts/benchmark.py

  参考: MySQL の投入が PostgreSQL より遅いのは正常（InnoDB の二次索引の更新）。
        2,000 万行を超えるなら .env の PARTLAB_MYSQL_BUFFER_POOL を 2G 以上に。

  接続: psql -h 127.0.0.1 -p 15432 -U lab partlab
        mysql -h 127.0.0.1 -P 13306 -u lab -p partlab
  文書: db-partitioning-lab/README.md
STEPS
    ;;
    sharding) cat <<'STEPS'
  cd sharding-lab

  1) 三つのアプリをそれぞれ別の端末で（同時に立てないと比較にならない）
       cd spring-app && mvn spring-boot:run                              # :8080
       cd python-app && pip install -r requirements.txt && uvicorn app.main:app --port 8081
       cd node-app   && npm install && npm start                         # :8082
  2) 同じ customer_id が三つのアプリで同じシャードへ行くかを確認
       ./scripts/compare_apps.sh 50
  3) データを入れて分布を見る
       python3 scripts/seed_shards.py
       ./scripts/test_distribution.sh
  4) テスト全体（Python 42 件 + Node 11 件）
       ./run_tests.sh

  次の段（リシャーディング）: ./lab.sh up shard4
  文書: sharding-lab/README.md, SHARD_KEY_DESIGN.md
STEPS
    ;;
    shard4) cat <<'STEPS'
  cd sharding-lab        # 無停止リシャーディング（shard0〜3 がすでに立っていること）

  1) 全体を段ごとに止めながら
       ./scripts/run_resharding_demo.sh
  2) 手でやるなら
       python3 -m resharding.cli begin-dual-write --add-shard shard4
       python3 -m resharding.cli status
  3) リシャーディング中に無停止かを検証（別の端末で流し続ける）
       ./scripts/traffic.sh

  文書: sharding-lab/RESHARDING_PLAYBOOK.md, MULTI_HOST.md
STEPS
    ;;
    scale) cat <<'STEPS'
  cd scale-lab        # 合否のない計測。数値は「この機械での相対比較」としてだけ読む

  1) 規模を上げながら運用操作の時間を測る
       python3 scripts/generate_scale_data.py --rows 10000000
       python3 scripts/measure_at_scale.py --include-alter --include-backup
       python3 scripts/generate_scale_data.py --rows 100000000   # 同じ表を 1 億まで増やす
       python3 scripts/measure_at_scale.py --include-alter --include-backup
       python3 scripts/compare_scales.py                          # 定数 / 線形 / 超線形の判定
  2) サーバパラメータの A/B
       python3 scripts/tuning_ab.py --var innodb_flush_log_at_trx_commit --values 1,2,0
       python3 scripts/tuning_ab.py --db pg --var synchronous_commit --values on,off
  3) ハードウェア障害の注入（Linux のみ・sudo が要る。先に ./lab.sh doctor）
       sudo scripts/inject_hw_failure.sh setup          # 4GB の loop ディスク
       docker compose --profile hw up -d scalelab-hw-mysql
       python3 scripts/hw_probe.py --duration 150        # 端末 1
       sudo scripts/inject_hw_failure.sh scenario        # 端末 2
       sudo scripts/inject_hw_failure.sh teardown        # 片付け

  文書: scale-lab/README.md
STEPS
    ;;
    citus) cat <<'STEPS'
  cd citus-lab        # 分散 PostgreSQL。アプリではなく DB がルーティングする

  1) ワーカ 3 台を登録 → 分散 / 参照テーブル + データ
       ./scripts/01-register-workers.sh
       ./scripts/02-setup-tables.sh
  2) 見どころ — 実行計画で交差シャードの結合を観察する
       ./scripts/03-query-demos.sh
  3) 障害とリバランス
       ./scripts/04-failure-demo.sh
       ./scripts/05-rebalance-demo.sh
  4) 実クラスタでの検証 5 項目（README の「検証の水準」を断定する）
       ./scripts/verify.sh

  接続: psql -h 127.0.0.1 -p 15440 -U postgres shardlab
  文書: citus-lab/README.md, COMPARISON.md
STEPS
    ;;
    design) cat <<'STEPS'
  シャードキー設計のプレイブック（コンテナは要らない。そのまま動く）

       cd design-lab
       python3 scripts/analyze_shard_key.py \
         --log samples/ecommerce_workload.jsonl \
         --keys customer_id,order_id,seller_id,region --shards 8

  自分のワークロードで評価するなら、pipeline/ が実アプリ（Mastodon）から
  クエリログを取って同じ形の jsonl にするところまでを通してある。

  文書: design-lab/SHARD_KEY_PLAYBOOK.md, design-lab/pipeline/README.md
STEPS
    ;;
  esac
  echo
  case "$name" in
    design) echo "  ${C_DIM}全体の状態: ./lab.sh status${C_RST}" ;;
    *)      echo "  ${C_DIM}停止: ./lab.sh down $name   |   全体の状態: ./lab.sh status${C_RST}" ;;
  esac
}

cmd_down() {
  local name="${1:-}"
  local dir compose
  dir="$(lab_field "$name" 2)"; compose="$(lab_field "$name" 3)"
  [ -z "$dir" ] && { echo "知らないラボ: $name"; exit 1; }
  echo "${C_BLU}[down]${C_RST} $name"
  read -p "  ボリューム（データ）も削除しますか？ (yes/no) " ans
  if [ "$ans" = "yes" ]; then
    (cd "$dir" && docker compose -f "$compose" down -v)
    echo "  データまで削除しました"
  else
    (cd "$dir" && docker compose -f "$compose" down)
    echo "  コンテナだけ停止（データはボリュームに残る）"
  fi
}

cmd_list() {
  echo "${C_BLD}使えるラボ${C_RST}"
  {
    echo "名前|メモリ|説明"
    echo "$LABS" | while IFS='|' read -r n d c m desc; do
      [ -z "$n" ] && continue
      echo "$n|${m}MB|$desc"
    done
  } | { command -v column >/dev/null 2>&1 && column -t -s'|' || awk -F'|' '{printf "%-13s %-8s %s\n", $1, $2, $3}'; } | sed 's/^/  /'
  echo
  echo "  ${C_DIM}compose のないラボ: design-lab（スクリプトだけで動く。${C_RST}"
  echo "  ${C_DIM}                    pipeline/setup_mastodon.sh は Mastodon 側の compose を使う）${C_RST}"
  echo
  echo "  ${C_DIM}起動したあと何をするか分からなければ: ./lab.sh next <ラボ>${C_RST}"
}

cmd_status() {
  echo "${C_BLD}ラボの状態${C_RST}"

  if ! docker info >/dev/null 2>&1; then
    echo "  ${C_RED}✗${C_RST} docker デーモンに接続できません。Docker Desktop か dockerd を先に起動してください。"
    echo "  ${C_DIM}（デーモンがなくても ./lab.sh list, ports は動きます）${C_RST}"
    return 1
  fi

  echo "$LABS" | while IFS='|' read -r n d c m desc; do
    [ -z "$n" ] && continue
    local running out
    # set -o pipefail を入れているので `... | wc -l || echo 0` と書くと、docker が
    # 失敗したときに wc の "0" と echo の "0" が両方入って "0\n0" になる。
    # だから一覧を先に受けて、行数を別に数える。
    out="$( (cd "$d" 2>/dev/null && docker compose -f "$c" ps -q 2>/dev/null) || true )"
    running="$(printf '%s' "$out" | grep -c . || true)"
    if [ "${running:-0}" -gt 0 ]; then
      printf "  ${C_GRN}●${C_RST} %-10s コンテナ %s 個\n" "$n" "$running"
    else
      printf "  ${C_DIM}○ %-10s 停止${C_RST}\n" "$n"
    fi
  done

  echo
  echo "${C_BLD}資源の使用量${C_RST}"
  local total
  total=$(docker ps -q 2>/dev/null | wc -l)
  echo "  実行中のコンテナ: ${total} 個"
  if [ "${total:-0}" -gt 0 ]; then
    echo "  メモリ上位 5 個:"
    docker stats --no-stream --format "    {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}" 2>/dev/null \
      | sort -t$'\t' -k2 -hr | head -5 | expand -t 28
    local sum
    sum=$(docker stats --no-stream --format "{{.MemUsage}}" 2>/dev/null \
      | awk -F'/' '{print $1}' | sed 's/MiB//; s/GiB/*1024/' \
      | awk '{ if ($0 ~ /\*/) { split($0,a,"*"); s+=a[1]*a[2] } else s+=$0 } END {printf "%.0f", s}')
    echo "  合計メモリ: 約 ${sum:-?}MB"
  fi

  # scale-lab のハードウェア障害の状態も一緒に
  if [ -f /var/tmp/scale-lab-hw/.scale-lab-owned ]; then
    echo
    echo "${C_BLD}scale-lab のハードウェアのラボ${C_RST}"
    (cd scale-lab && sudo -n ./scripts/inject_hw_failure.sh status 2>/dev/null | tail -6) \
      || echo "  （状態の確認に sudo が要る: sudo scale-lab/scripts/inject_hw_failure.sh status）"
  fi
}

cmd_watch() {
  echo "資源の使用量を監視（Ctrl+C で終了）"
  echo "見るところ: CPU が 100% に張り付くと計測が汚れる。"
  echo
  trap 'echo; echo "監視を終了しました。"; exit 0' INT
  while true; do
    clear 2>/dev/null || true
    echo "$(date '+%H:%M:%S')  db-lab の資源監視"
    echo "════════════════════════════════════════════════════════"
    docker stats --no-stream \
      --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}" 2>/dev/null | head -20
    echo
    if [ -r /proc/loadavg ]; then
      echo "システムの load average: $(cut -d' ' -f1-3 /proc/loadavg)  （コア $(nproc) 個）"
    fi
    sleep 3
  done
}

# 規約上ホストに開くポート。変更の規則と根拠は PORTS.md に。
# ポート|環境変数|ラボ|サービス
PORTS="
13306|PARTLAB_MYSQL_PORT|partitioning|MySQL
15432|PARTLAB_PG_PORT|partitioning|PostgreSQL
13307|SHARD0_PORT|sharding|shard0
13308|SHARD1_PORT|sharding|shard1
13309|SHARD2_PORT|sharding|shard2
13310|SHARD3_PORT|sharding|shard3
13311|SHARD4_PORT|shard4|shard4 (resharding)
13320|SCALELAB_MYSQL_PORT|scale|MySQL (measure)
13321|SCALELAB_HW_MYSQL_PORT|scale|MySQL (profile hw)
15420|SCALELAB_PG_PORT|scale|PostgreSQL (measure)
15421|SCALELAB_HW_PG_PORT|scale|PostgreSQL (profile hw)
15440|CITUS_COORD_PORT|citus|Citus coordinator
"

# ポートが LISTEN 中なら 0。ss → lsof → bash /dev/tcp の順で、あるものを使う。
port_busy() {
  local port="$1"
  if command -v ss >/dev/null 2>&1; then
    ss -ltnH "sport = :$port" 2>/dev/null | grep -q . && return 0 || return 1
  elif command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && return 0 || return 1
  else
    (exec 3<>/dev/tcp/127.0.0.1/"$port") >/dev/null 2>&1 && return 0 || return 1
  fi
}

# そのポートを掴んでいるのがこのラボのコンテナなら名前を、違えば空文字列を出す。
port_owner_container() {
  docker ps --filter "publish=$1" --format '{{.Names}}' 2>/dev/null | head -1
}

cmd_ports() {
  echo "${C_BLD}ポートの点検${C_RST} ${C_DIM}（規約: PORTS.md）${C_RST}"
  echo

  # パイプ（echo | while）はサブシェルなのでカウンタが消える。
  # 衝突の件数だけ一時ファイルに書いて、ループの外で数える。
  # trap ... RETURN は全域なので、あとで別の関数が終わるときにも走って
  # （$tmp がスコープ外で）set -u に当たる。だから最後に自分で消す。
  local tmp; tmp="$(mktemp)"

  # 全角文字は printf がバイトで数えるので幅が崩れる。見出しは ASCII のままにする。
  printf "  %-7s %-12s %-24s %s\n" "PORT" "LAB" "SERVICE" "STATE"
  echo "  ─────────────────────────────────────────────────────────────"
  while IFS='|' read -r port var lab svc; do
    [ -z "$port" ] && continue
    # .env で上書きしていればその値を見る
    local effective="${!var:-$port}"
    local state owner
    if port_busy "$effective"; then
      owner="$(port_owner_container "$effective")"
      if [ -n "$owner" ]; then
        state="${C_GRN}● 使用中 — このラボのコンテナ ($owner)${C_RST}"
      else
        state="${C_RED}✗ 衝突 — ラボと無関係なプロセスが掴んでいる${C_RST}"
        echo "$effective" >> "$tmp"
      fi
    else
      state="${C_DIM}○ 空いている${C_RST}"
    fi
    local shown="$effective"
    [ "$effective" != "$port" ] && shown="$effective*"
    printf "  %-7s %-12s %-24s %b\n" "$shown" "$lab" "$svc" "$state"
  done <<< "$PORTS"

  echo
  local conflicts; conflicts="$(wc -l < "$tmp" | tr -d ' ')"
  rm -f "$tmp"

  if [ "$conflicts" -eq 0 ]; then
    echo "  ${C_GRN}✓${C_RST} 衝突なし"
  else
    echo "  ${C_RED}✗${C_RST} ${conflicts} 個のポートをラボと無関係なプロセスが使っています。"
    echo
    echo "  ${C_DIM}誰が使っているか:${C_RST}    sudo ss -ltnp | grep <ポート>"
    echo "  ${C_DIM}ラボのポートを移す:${C_RST}  そのラボのフォルダで cp .env.example .env して直す"
    echo "  ${C_DIM}詳しくは:${C_RST}            PORTS.md"
  fi
  echo
  echo "  ${C_DIM}* は .env で既定値から変えたポート${C_RST}"
}

cmd_down_all() {
  echo "${C_YEL}すべてのラボを停止します${C_RST}"
  read -p "ボリューム（データ）まで削除しますか？ (yes/no) " ans
  local vflag=""
  [ "$ans" = "yes" ] && vflag="-v"
  echo "$LABS" | while IFS='|' read -r n d c m desc; do
    [ -z "$n" ] && continue
    if [ -f "$d/$c" ]; then
      echo "  [down] $n"
      (cd "$d" && docker compose -f "$c" down $vflag >/dev/null 2>&1) || true
    fi
  done
  echo "完了。残っているコンテナ: $(docker ps -q | wc -l) 個"
  echo
  echo "${C_DIM}scale-lab のハードウェアのラボは別に片付ける:${C_RST}"
  echo "  sudo scale-lab/scripts/inject_hw_failure.sh teardown"
}

# ═══════════════════════════════════════════════════════════════════
case "${1:-help}" in
  doctor)   cmd_doctor ;;
  list)     cmd_list ;;
  up)       shift; cmd_up "$@" ;;
  down)     shift; cmd_down "$@" ;;
  status)   cmd_status ;;
  ports)    cmd_ports ;;
  next)     shift; cmd_next "$@" ;;
  watch)    cmd_watch ;;
  down-all) cmd_down_all ;;
  help|-h|--help)
    cat <<USAGE
使い方: ./lab.sh <コマンド>

  doctor      この機械の診断（何ができるか）
  list        ラボの一覧
  up <ラボ>   起動
  next <ラボ> そのラボで次にやること（up のあと自動でも出る）
  down <ラボ> 停止
  status      全体の状態 + 資源の使用量
  ports       ポート衝突の点検（規約: PORTS.md）
  watch       資源を実時間で監視
  down-all    全部停止

はじめてなら: ./lab.sh doctor  →  ./lab.sh list  →  ./lab.sh up partitioning
詰まったら:   ./lab.sh next <ラボ>
USAGE
    ;;
  *)
    echo "知らないコマンド: $1" >&2
    echo "  ./lab.sh help で一覧が出ます。" >&2
    exit 1 ;;
esac
