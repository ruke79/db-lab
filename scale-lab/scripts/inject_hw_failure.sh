#!/usr/bin/env bash
# ハードウェア障害の注入 — 専用の loop ディスクに device-mapper で「本物の」ブロック I/O 障害をかける。
#
#   loop ファイル（/var/tmp/scale-lab-hw/disk.img）→ /dev/loopN → dm "scalelab-hw" → ext4 → mnt/
#   scalelab-hw-mysql のデータディレクトリが mnt/mysql、scalelab-hw-pg は mnt/pg である。
#   二つのエンジンを同じディスクに載せれば、scenario 一回で両方の反応を比べられる。
#   dm のテーブルだけを差し替えれば（linear ↔ delay / flakey / error）、その上の MySQL が障害をそのまま受ける。
#
# 安全装置は 4 重
#   1. 専用の loop デバイスだけ: このスクリプトが作った loop ファイルに付いたデバイスしか触らない
#   2. マーカーの検査: /var/tmp/scale-lab-hw/.scale-lab-owned が無ければ、どの障害もかけない
#   3. 確認の入力: fill と crash は決められた文字列を自分で打たないと進まない
#   4. crash は環境変数 SCALE_LAB_ALLOW_CRASH=yes まで要る（ふだん使いの機械では実行しない）
#
# 使い方（root が必要）
#   sudo ./inject_hw_failure.sh setup [サイズMB=4096]  loop ディスクの作成・フォーマット・マウント
#   sudo ./inject_hw_failure.sh status
#   sudo ./inject_hw_failure.sh disk-slow <ms>        すべての I/O に遅延（dm-delay）— 「遅い成功」
#   sudo ./inject_hw_failure.sh disk-flaky <up> <down> up 秒は正常 / down 秒はすべての I/O 失敗、を繰り返す（dm-flakey）
#   sudo ./inject_hw_failure.sh disk-error            すべての I/O が失敗（dm-error）
#   sudo ./inject_hw_failure.sh restore               正常（linear）に戻す
#   sudo ./inject_hw_failure.sh scenario              基準線→slow→restore→flaky→restore を自動で進める
#   sudo ./inject_hw_failure.sh fill                  ファイルシステムを埋めて ENOSPC を再現する（確認の入力）
#   sudo ./inject_hw_failure.sh teardown              すべて解除して削除する
#   sudo SCALE_LAB_ALLOW_CRASH=yes ./inject_hw_failure.sh crash   カーネルクラッシュ（sysrq-c、確認の入力）
#
# 障害の切り替えはすべて events.log にタイムスタンプ付きで残る（hw_probe.py の結果と突き合わせるため）。
set -euo pipefail

BASE=/var/tmp/scale-lab-hw
IMG=$BASE/disk.img
MNT=$BASE/mnt
MARKER=$BASE/.scale-lab-owned
LOOPFILE=$BASE/loopdev
EVENTS=$BASE/events.log
DM=scalelab-hw
DB_UID=999   # mysql:8.0 イメージの mysql、postgres:16 イメージの postgres ユーザ（どちらも 999）

die() { echo "error: $*" >&2; exit 1; }
log_event() {
  local line
  line="$(date '+%Y-%m-%dT%H:%M:%S.%3N') $*"
  echo "$line" | tee -a "$EVENTS"
}

need_root() { [ "$(id -u)" -eq 0 ] || die "root is required: sudo $0 $*"; }

owned() {
  [ -f "$MARKER" ] || die "no marker ($MARKER) - this script only touches a disk it created with setup"
  [ -f "$LOOPFILE" ] || die "no record of a loop device - run setup first"
  LOOP=$(cat "$LOOPFILE")
  # 記録された loop デバイスが本当にこちらのイメージファイルに付いているかを確かめる
  losetup -n -O BACK-FILE "$LOOP" 2>/dev/null | sed "s/[[:space:]]*$//" | grep -qxF "$IMG" \
    || die "$LOOP is not attached to $IMG - it may be another device, so stopping here"
  dmsetup info "$DM" >/dev/null 2>&1 || die "no dm device $DM"
  SECTORS=$(blockdev --getsz "$LOOP")
}

swap_table() {  # $1 = dm テーブルの一行、$2 = 説明
  owned
  # 障害中に suspend がファイルシステムの flush を待って止まらないよう noflush / nolockfs
  dmsetup suspend --noflush --nolockfs "$DM"
  dmsetup load "$DM" --table "$1"
  dmsetup resume "$DM"
  log_event "$2 | table: $1"
}

cmd_setup() {
  local size_mb=${1:-4096}
  dmsetup info "$DM" >/dev/null 2>&1 && die "$DM already exists (check status; run teardown to rebuild)"
  modprobe dm_delay; modprobe dm_flakey
  mkdir -p "$MNT"
  touch "$MARKER"
  fallocate -l "${size_mb}M" "$IMG"
  LOOP=$(losetup --find --show "$IMG")
  echo "$LOOP" > "$LOOPFILE"
  SECTORS=$(blockdev --getsz "$LOOP")
  dmsetup create "$DM" --table "0 $SECTORS linear $LOOP 0"
  mkfs.ext4 -q -L scalelab-hw "/dev/mapper/$DM"
  mount "/dev/mapper/$DM" "$MNT"
  mkdir -p "$MNT/mysql" "$MNT/pg"
  chown "$DB_UID:$DB_UID" "$MNT/mysql" "$MNT/pg"
  chmod 700 "$MNT/pg"   # initdb が要求する
  : > "$EVENTS"; chmod 644 "$EVENTS"
  log_event "setup ${size_mb}MB $LOOP -> /dev/mapper/$DM -> $MNT"
  echo "next: (cd scale-lab && docker compose --profile hw up -d scalelab-hw-mysql scalelab-hw-pg)"
}

cmd_status() {
  if ! dmsetup info "$DM" >/dev/null 2>&1; then echo "scale-lab hardware lab: not set up yet"; return; fi
  echo "dm table  : $(dmsetup table "$DM")"
  echo "loop      : $(cat "$LOOPFILE" 2>/dev/null) ← $IMG"
  findmnt -n -o TARGET,SOURCE,FSTYPE "$MNT" 2>/dev/null | sed 's/^/mount     : /' || echo "mount     : none"
  df -h "$MNT" 2>/dev/null | tail -1 | sed 's/^/capacity  : /' || true
  echo "recent events:"; tail -5 "$EVENTS" 2>/dev/null | sed 's/^/  /'
}

cmd_disk_slow() {
  local ms=${1:?"give the delay in ms: disk-slow 100"}
  owned; swap_table "0 $SECTORS delay $LOOP 0 $ms" "disk-slow ${ms}ms"
}

cmd_disk_flaky() {
  local up=${1:?"up seconds"}; local down=${2:?"down seconds"}
  owned; swap_table "0 $SECTORS flakey $LOOP 0 $up $down" "disk-flaky up=${up}s down=${down}s"
}

cmd_disk_error() { owned; swap_table "0 $SECTORS error" "disk-error"; }

cmd_restore() { owned; swap_table "0 $SECTORS linear $LOOP 0" "restore"; }

cmd_scenario() {
  owned
  # 前の障害で ext4 が読み取り専用（emergency_ro）になっていると MySQL が起動できず、観察するものがない
  if findmnt -n -o OPTIONS "$MNT" | grep -qE '(^|,)(ro|emergency_ro)(,|$)'; then
    die "the filesystem is read-only - run teardown, then setup, and try again"
  fi
  local slow_ms=${SLOW_MS:-100}
  log_event "scenario start (baseline 20s)"; sleep 20
  cmd_disk_slow "$slow_ms";               sleep 30
  cmd_restore;                            sleep 20
  cmd_disk_flaky 5 2;                     sleep 30
  cmd_restore
  log_event "scenario end (waiting 30 more seconds before hw_probe stops, to keep observing)"
}

confirm() {  # $1 = 打ち込むべき文字列
  local ans
  read -r -p "type exactly '$1' to continue: " ans
  [ "$ans" = "$1" ] || die "the confirmation did not match - stopping"
}

cmd_fill() {
  owned
  confirm "fill scalelab-hw"
  log_event "fill start"
  dd if=/dev/zero of="$MNT/fill.bin" bs=1M status=none 2>/dev/null || true
  log_event "fill done (ENOSPC) - to undo: rm $MNT/fill.bin"
  df -h "$MNT" | tail -1
}

cmd_teardown() {
  if [ -f "$MARKER" ] || dmsetup info "$DM" >/dev/null 2>&1; then
    docker rm -f scalelab-hw-mysql scalelab-hw-pg >/dev/null 2>&1 || true
    if dmsetup info "$DM" >/dev/null 2>&1; then
      # 障害状態のままだと umount が止まりうるので、先に正常なテーブルへ戻す
      local loop; loop=$(cat "$LOOPFILE" 2>/dev/null || true)
      if [ -n "$loop" ]; then
        dmsetup suspend --noflush --nolockfs "$DM" || true
        dmsetup load "$DM" --table "0 $(blockdev --getsz "$loop") linear $loop 0" || true
        dmsetup resume "$DM" || true
      fi
      umount "$MNT" 2>/dev/null || umount -l "$MNT" 2>/dev/null || true
      dmsetup remove "$DM"
    fi
    [ -f "$LOOPFILE" ] && losetup -d "$(cat "$LOOPFILE")" 2>/dev/null || true
    rm -rf "$BASE"
    echo "teardown done"
  else
    echo "nothing to clean up"
  fi
}

cmd_crash() {
  [ "${SCALE_LAB_ALLOW_CRASH:-}" = "yes" ] || die "crash needs SCALE_LAB_ALLOW_CRASH=yes (use a VM or a spare machine only)"
  echo "warning: this crashes the kernel immediately. Every unsaved piece of work is lost."
  confirm "crash $(hostname)"
  log_event "crash (sysrq-c)"
  sync
  echo 1 > /proc/sys/kernel/sysrq
  echo c > /proc/sysrq-trigger
}

main() {
  local cmd=${1:-}; shift || true
  case "$cmd" in
    status) cmd_status ;;
    setup|disk-slow|disk-flaky|disk-error|restore|scenario|fill|teardown|crash)
      need_root "$cmd" "$@"
      "cmd_${cmd//-/_}" "$@" ;;
    *) sed -n '2,30p' "$0"; exit 1 ;;
  esac
}
main "$@"
