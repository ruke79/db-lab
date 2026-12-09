#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════
#  物理 2 台構成の自動化 — シャードを 2 つのマシンに分けて置く
# ═══════════════════════════════════════════════════════════════════
#
# これが必要になるのはいつか:
#   複数インスタンス（setup_multi_instance_mysql.sh）では検証できないもの —
#   **本物のネットワークが挟まった状態** の挙動だ。
#     - 停止の確認と同時スナップショットが、ネットワーク遅延（0.1〜数 ms）を挟んでも成立するか
#     - バックフィルがインスタンス間の実際の帯域にどう左右されるか
#     - 1 台がまるごと消えたとき（ケーブルを抜く・スリープ）に何が起きるか
#
# 前提:
#   - 2 台が互いに IP で到達できる（同じ LAN または Tailscale）
#   - リモート側へ SSH の鍵認証で入れる
#   - 両方に mysql-server が入っている（無ければ --install で自動導入）
#
# 使い方（ローカル側で実行する）:
#   ./setup_two_hosts.sh check   <リモートホスト>          # 事前診断のみ
#   ./setup_two_hosts.sh setup   <リモートホスト> [ローカルのシャード数] [リモートのシャード数]
#   ./setup_two_hosts.sh status  <リモートホスト>
#   ./setup_two_hosts.sh latency <リモートホスト>          # ネットワーク遅延の測定
#   ./setup_two_hosts.sh teardown <リモートホスト>
#
# 例: ./setup_two_hosts.sh setup <remote-host> 2 2
#     → ローカルに shard0,1 (:13307,13308) / リモートに shard2,3 (:13307,13308)
set -uo pipefail
cd "$(dirname "$0")/.."
LAB_ROOT="$(pwd)"

C_RED=$'\033[31m'; C_GRN=$'\033[32m'; C_YEL=$'\033[33m'; C_RST=$'\033[0m'; C_BLD=$'\033[1m'
ok(){   echo "  ${C_GRN}✓${C_RST} $*"; }
bad(){  echo "  ${C_RED}✗${C_RST} $*"; }
warn(){ echo "  ${C_YEL}!${C_RST} $*"; }

# docker-compose-shards.yml / config/shards.yml の既定値と同じ開始ポート。
BASE_PORT="${BASE_PORT:-13307}"
SSH_OPTS="-o ConnectTimeout=8 -o BatchMode=yes -o StrictHostKeyChecking=accept-new"

# ═══════════════════════════════════════════════════════════════════
cmd_check() {
  local host="$1"
  local fails=0
  echo "${C_BLD}preflight check: $host${C_RST}"
  echo

  echo "network"
  if ping -c 2 -W 3 "$host" >/dev/null 2>&1; then
    local rtt
    rtt=$(ping -c 5 -q "$host" 2>/dev/null | tail -1 | awk -F'/' '{print $5}')
    ok "reachable (RTT avg ${rtt:-?}ms)"
    # 遅延が大きければ警告する — 停止確認の再試行間隔に影響する
    if [ -n "${rtt:-}" ] && awk "BEGIN{exit !($rtt > 20)}"; then
      warn "the latency is high (${rtt}ms). raise --quiesce-interval for backup_consistent.py"
    fi
  else
    bad "ping failed - check Tailscale and the firewall"; fails=$((fails+1))
  fi

  echo "SSH"
  if ssh $SSH_OPTS "$host" true 2>/dev/null; then
    ok "key-based login works"
    if ssh $SSH_OPTS "$host" "sudo -n true" 2>/dev/null; then
      ok "passwordless sudo works"
    else
      bad "sudo asks for a password - starting mysqld on the remote side will be blocked"
      echo "      fix: on the remote host, 'echo \"\$USER ALL=(ALL) NOPASSWD: ALL\" | sudo tee /etc/sudoers.d/lab'"
      fails=$((fails+1))
    fi
  else
    bad "SSH failed - register your key with ssh-copy-id"; fails=$((fails+1))
  fi

  echo "the remote environment"
  local arch mem
  arch=$(ssh $SSH_OPTS "$host" "uname -m" 2>/dev/null || echo "?")
  echo "      architecture: $arch"
  [ "$arch" = "arm64" ] || [ "$arch" = "aarch64" ] && \
    warn "arm64 - MySQL is fine, but some images (Mastodon and the like) have no arm64 build"
  if ssh $SSH_OPTS "$host" "command -v mysqld" >/dev/null 2>&1; then
    ok "mysqld is installed: $(ssh $SSH_OPTS "$host" "mysqld --version" 2>/dev/null | grep -o 'Ver [0-9.]*')"
  else
    warn "no mysqld - install it with the --install option during setup, or by hand"
  fi
  if ssh $SSH_OPTS "$host" "test -d '$LAB_ROOT'" 2>/dev/null; then
    ok "the lab directory is there: $LAB_ROOT"
  else
    warn "no lab directory on the remote host - setup will copy it with rsync"
  fi

  echo "port reachability (needed once the remote mysqld is up)"
  echo "      by default MySQL binds to 127.0.0.1 only."
  echo "      setup starts it with --bind-address=0.0.0.0 and creates an account for remote access."

  echo
  [ $fails -eq 0 ] && echo "${C_GRN}checks passed - setup can proceed${C_RST}" \
                   || echo "${C_RED}${fails} check(s) failed - fix them and try again${C_RST}"
  return $fails
}

# ═══════════════════════════════════════════════════════════════════
start_local_instances() {
  local n="$1" start_idx="$2"
  for i in $(seq 1 "$n"); do
    local port=$((BASE_PORT + i - 1))
    local idx=$((start_idx + i - 1))
    local dd="/var/lib/mysql-multi/inst$i"
    [ -d "$dd" ] || mysqld --initialize-insecure --datadir="$dd" --user=mysql
    if ! mysqladmin -uroot -h127.0.0.1 -P"$port" ping >/dev/null 2>&1; then
      mysqld --daemonize --user=mysql --datadir="$dd" --port="$port" \
        --socket="/var/run/mysqld/multi$i.sock" --pid-file="/var/run/mysqld/multi$i.pid" \
        --server-id=$((100+i)) --gtid-mode=ON --enforce-gtid-consistency=ON \
        --bind-address=0.0.0.0 \
        --log-bin="$dd/binlog" --log-error="$dd/err.log" --mysqlx=OFF
      sleep 2
    fi
    # リモート接続を許す account（ラボ専用 — 本番では使わないこと）
    mysql -uroot -h127.0.0.1 -P"$port" -e "
      CREATE USER IF NOT EXISTS 'lab'@'%' IDENTIFIED BY 'labpass';
      GRANT ALL ON *.* TO 'lab'@'%'; FLUSH PRIVILEGES;
      CREATE DATABASE IF NOT EXISTS shard$idx;" 2>/dev/null
    mysql -uroot -h127.0.0.1 -P"$port" "shard$idx" <<'SQL' 2>/dev/null
CREATE TABLE IF NOT EXISTS orders (id BIGINT PRIMARY KEY, customer_id BIGINT NOT NULL,
  order_date DATE NOT NULL, region VARCHAR(8) NOT NULL, amount DECIMAL(12,2) NOT NULL,
  status VARCHAR(16) NOT NULL, INDEX idx_customer_id (customer_id)) ENGINE=InnoDB;
CREATE TABLE IF NOT EXISTS order_index (order_id BIGINT PRIMARY KEY, customer_id BIGINT NOT NULL) ENGINE=InnoDB;
SQL
    ok "local shard$idx :$port"
  done
}

cmd_setup() {
  local host="$1" nlocal="${2:-2}" nremote="${3:-2}"
  echo "${C_BLD}two physical hosts: ${nlocal} local shard(s) + ${nremote} shard(s) on ${host}${C_RST}"
  echo
  cmd_check "$host" || { echo "the checks failed - stopping here"; return 1; }
  echo

  echo "[1/4] starting the local instances"
  mkdir -p /var/run/mysqld /var/lib/mysql-multi
  chown mysql /var/run/mysqld /var/lib/mysql-multi 2>/dev/null || true
  start_local_instances "$nlocal" 0

  echo "[2/4] syncing the lab code to the remote host"
  ssh $SSH_OPTS "$host" "mkdir -p '$LAB_ROOT'" 2>/dev/null
  if command -v rsync >/dev/null 2>&1; then
    rsync -az --exclude backups --exclude '__pycache__' --exclude '*.pyc' \
      "$LAB_ROOT/" "$host:$LAB_ROOT/" 2>/dev/null && ok "rsync done" || warn "rsync failed"
  else
    warn "no rsync - prepare the code on the remote host by hand"
  fi

  echo "[3/4] starting the remote instances"
  ssh $SSH_OPTS "$host" "sudo bash -s" <<REMOTE 2>&1 | sed 's/^/      /'
set -uo pipefail
command -v mysqld >/dev/null || { export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; apt-get install -y -qq mysql-server; }
mkdir -p /var/run/mysqld /var/lib/mysql-multi
chown mysql /var/run/mysqld /var/lib/mysql-multi 2>/dev/null || true
for i in \$(seq 1 $nremote); do
  port=\$(( $BASE_PORT + i - 1 ))
  idx=\$(( $nlocal + i - 1 ))
  dd="/var/lib/mysql-multi/inst\$i"
  [ -d "\$dd" ] || mysqld --initialize-insecure --datadir="\$dd" --user=mysql
  if ! mysqladmin -uroot -h127.0.0.1 -P"\$port" ping >/dev/null 2>&1; then
    mysqld --daemonize --user=mysql --datadir="\$dd" --port="\$port" \
      --socket="/var/run/mysqld/multi\$i.sock" --pid-file="/var/run/mysqld/multi\$i.pid" \
      --server-id=\$((200+i)) --gtid-mode=ON --enforce-gtid-consistency=ON \
      --bind-address=0.0.0.0 --log-bin="\$dd/binlog" --log-error="\$dd/err.log" --mysqlx=OFF
    sleep 2
  fi
  mysql -uroot -h127.0.0.1 -P"\$port" -e "
    CREATE USER IF NOT EXISTS 'lab'@'%' IDENTIFIED BY 'labpass';
    GRANT ALL ON *.* TO 'lab'@'%'; FLUSH PRIVILEGES;
    CREATE DATABASE IF NOT EXISTS shard\$idx;" 2>/dev/null
  mysql -uroot -h127.0.0.1 -P"\$port" "shard\$idx" -e "
    CREATE TABLE IF NOT EXISTS orders (id BIGINT PRIMARY KEY, customer_id BIGINT NOT NULL,
      order_date DATE NOT NULL, region VARCHAR(8) NOT NULL, amount DECIMAL(12,2) NOT NULL,
      status VARCHAR(16) NOT NULL, INDEX idx_customer_id (customer_id)) ENGINE=InnoDB;
    CREATE TABLE IF NOT EXISTS order_index (order_id BIGINT PRIMARY KEY, customer_id BIGINT NOT NULL) ENGINE=InnoDB;" 2>/dev/null
  echo "remote shard\$idx :\$port"
done
REMOTE

  # config/shards.yml には触らない。あれは 1 台構成のテンプレートで、
  # ここで作るのはローカルとリモートが混ざった別のトポロジだ。上書きすると戻しにくい。
  local registry="config/shards.two-hosts.yml"
  echo "[4/4] writing the shard registry ($registry)"
  {
    echo "# two physical hosts - ${nlocal} local shard(s) + ${nremote} shard(s) on ${host}"
    echo "# the remote shards go over a real network (latency and disconnects actually happen)"
    echo "# written by setup_two_hosts.sh (rerunning it overwrites this file)"
    echo "shards:"
    for i in $(seq 0 $((nlocal-1))); do
      echo "  - {id: shard$i, host: 127.0.0.1, port: $((BASE_PORT+i)), database: shard$i, user: root, password: \"\"}"
    done
    for i in $(seq 0 $((nremote-1))); do
      local idx=$((nlocal+i))
      echo "  - {id: shard$idx, host: $host, port: $((BASE_PORT+i)), database: shard$idx, user: lab, password: labpass}"
    done
  } > "$registry"
  ok "wrote $registry"
  echo
  cat "$registry" | sed 's/^/      /'
  echo
  warn "point the apps and tools at this registry:  export SHARDS_CONFIG=$LAB_ROOT/$registry"

  echo
  echo "checking the connections:"
  python3 - <<'PY' 2>&1 | sed 's/^/      /'
import sys; sys.path.insert(0,'.')
from resharding.db import load_shard_registry, connect
reg = load_shard_registry()
for s in reg:
    try:
        with connect(s, reg) as c:
            cur=c.cursor(); cur.execute("SELECT @@port, LEFT(@@server_uuid,13)")
            p,u = cur.fetchone(); cur.close()
        print(f"  ✓ {s:<8} {reg[s]['host']}:{p} uuid={u}")
    except Exception as e:
        print(f"  ✗ {s:<8} {reg[s]['host']}  {type(e).__name__}: {str(e)[:60]}")
PY

  echo
  echo "${C_BLD}next steps${C_RST}"
  echo "  measure the network latency : ./scripts/setup_two_hosts.sh latency $host"
  echo "  globally consistent backup  : python3 scripts/backup_consistent.py --quiesce-interval 0.6"
  echo "  the resharding cycle        : python3 scripts/resharding_multi_instance.py"
  echo "  a real disconnect           : (on the remote host) sudo iptables -A INPUT -p tcp --dport $BASE_PORT -j DROP"
}

# ═══════════════════════════════════════════════════════════════════
cmd_latency() {
  local host="$1"
  echo "${C_BLD}measuring the network latency: $host${C_RST}"
  echo
  echo "ICMP RTT:"
  ping -c 10 -q "$host" 2>/dev/null | tail -2 | sed 's/^/  /'
  echo
  echo "MySQL query round trip (the latency a real application sees):"
  python3 - "$host" <<'PY'
import sys, time
sys.path.insert(0,'.')
from resharding.db import load_shard_registry, connect
reg = load_shard_registry()
for s, cfg in reg.items():
    where = "local " if cfg["host"] in ("127.0.0.1","localhost") else "remote"
    try:
        with connect(s, reg) as c:
            cur = c.cursor()
            cur.execute("SELECT 1"); cur.fetchone()  # warm-up (the result must be consumed)
            times = []
            for _ in range(20):
                t0 = time.perf_counter(); cur.execute("SELECT 1"); cur.fetchone()
                times.append((time.perf_counter()-t0)*1000)
            cur.close()
        times.sort()
        print(f"  {s:<8} [{where}] {cfg['host']}  "
              f"median {times[10]:.2f}ms  p95 {times[18]:.2f}ms")
    except Exception as e:
        print(f"  {s:<8} failed: {type(e).__name__}")
print()
print("  -> however much slower the remote side is, that is the real cost of the network.")
print("     work with many round trips, like a backfill, slows down by that gap x the number of trips.")
PY
}

cmd_status() {
  local host="${1:-}"
  echo "${C_BLD}local instances${C_RST}"
  for p in $(seq $BASE_PORT $((BASE_PORT+9))); do
    mysqladmin -uroot -h127.0.0.1 -P"$p" ping >/dev/null 2>&1 && \
      echo "  ✓ :$p $(mysql -uroot -h127.0.0.1 -P$p -N -e 'SELECT LEFT(@@server_uuid,13)' 2>/dev/null)"
  done
  [ -n "$host" ] && {
    echo "${C_BLD}remote instances ($host)${C_RST}"
    ssh $SSH_OPTS "$host" "for p in \$(seq $BASE_PORT \$(($BASE_PORT+9))); do
      mysqladmin -uroot -h127.0.0.1 -P\$p ping >/dev/null 2>&1 && echo \"  ✓ :\$p\"; done" 2>/dev/null \
      || echo "  (could not connect)"
  }
}

cmd_teardown() {
  local host="${1:-}"
  echo "stopping the local instances"
  pkill -f 'datadir=/var/lib/mysql-multi' 2>/dev/null && echo "  stopped" || echo "  nothing was running"
  [ -n "$host" ] && {
    echo "stopping the remote instances"
    ssh $SSH_OPTS "$host" "sudo pkill -f 'datadir=/var/lib/mysql-multi'" 2>/dev/null \
      && echo "  stopped" || echo "  (nothing was running, or could not connect)"
  }
  echo
  echo "to delete the data as well: rm -rf /var/lib/mysql-multi (on both hosts)"
}

case "${1:-}" in
  check)    shift; cmd_check "$@" ;;
  setup)    shift; cmd_setup "$@" ;;
  latency)  shift; cmd_latency "$@" ;;
  status)   shift; cmd_status "$@" ;;
  teardown) shift; cmd_teardown "$@" ;;
  *)
    cat <<USAGE
usage: $0 <command> <remote-host> [options]

  check    <host>                     preflight checks (network / SSH / sudo / mysqld)
  setup    <host> [local-n] [remote-n] start the instances on both hosts + write the registry
  latency  <host>                     measure the network latency (ICMP + a MySQL round trip)
  status   [host]                     the state of the instances
  teardown [host]                     stop everything

e.g.: $0 check <remote-host>
      $0 setup <remote-host> 2 2

run check first - an SSH key or sudo problem is by far the most common cause of failure.
USAGE
    exit 1 ;;
esac
