#!/usr/bin/env python3
"""
ディスク障害のあいだアプリケーションが遭うことを、1 秒ごとに記録する。

scalelab-hw-mysql または scalelab-hw-pg（データが障害注入用の loop ディスクの上にある）へ
書き込み（INSERT + COMMIT）を送り続けるが、
sharding-lab の実際のサーキットブレーカ（python-app/app/circuit.py）を通して呼ぶ。
1 秒ごとに成功 / 失敗 / 拒否の件数、遅延（p50 / p99 / max）、「遅い成功」（> --slow-ms）の件数、ブレーカの状態を出す。

確かめたいこと（サーキットブレーカは「遅い成功」を捕まえられない）:
  - disk-slow  : 書き込みは「成功」するが遅くなる → 失敗カウントに基づくブレーカは最後まで CLOSED
  - disk-flaky : 失敗が続くとブレーカが OPEN → 即座の拒否（fail fast）に変わる

使い方:
  python3 hw_probe.py --duration 150
  python3 hw_probe.py --db pg --duration 150 --slow-ms 50 --timeout 3
  python3 hw_probe.py --db pg --until-scenario-end   # scenario が終わって 30 秒後に自分で止まる
結果: results/hw-probe-<エンジン>-<時刻>.csv（秒ごとの集計）
"""
import argparse
import csv
import math
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

from scalelab_db import ENGINES, connect as db_connect

LAB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LAB_DIR.parent / "sharding-lab" / "python-app" / "app"))
from circuit import CircuitBreaker, CircuitOpenError  # noqa: E402


EVENTS = Path("/var/tmp/scale-lab-hw/events.log")

DDL = {
    "mysql": "CREATE TABLE IF NOT EXISTS probe (id BIGINT AUTO_INCREMENT PRIMARY KEY, "
             "ts DATETIME(3) NOT NULL, pad CHAR(100) NOT NULL)",
    "pg": "CREATE TABLE IF NOT EXISTS probe (id BIGSERIAL PRIMARY KEY, "
          "ts TIMESTAMP(3) NOT NULL, pad CHAR(100) NOT NULL)",
}
INSERT = {
    "mysql": "INSERT INTO probe (ts, pad) VALUES (NOW(3), REPEAT('x', 100))",
    "pg": "INSERT INTO probe (ts, pad) VALUES (now(), repeat('x', 100))",
}


def connect(engine, timeout):
    c = db_connect(engine, hw=True, timeout=timeout)
    if engine == "mysql":
        # クエリ自体にも上限を置く（アプリのリクエストタイムアウトの役割）。書き込みには MAX_EXECUTION_TIME が効かないので
        # innodb_lock_wait_timeout とコネクションのタイムアウト（read / write）に頼る。
        # PG では接続オプションの statement_timeout が同じ役割をする（scalelab_db.connect）。
        c.cursor().execute(f"SET SESSION innodb_lock_wait_timeout = {max(1, int(timeout))}")
    return c


def scenario_ended_since(start_wall):
    """probe の開始より後に events.log へ 'scenario end' が書かれていれば、その時刻（epoch）を返す。"""
    try:
        for line in EVENTS.read_text().splitlines():
            if " scenario end" in line:
                ts = datetime.fromisoformat(line.split(" ", 1)[0]).timestamp()
                if ts >= start_wall:
                    return ts
    except (OSError, ValueError):
        pass
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", choices=ENGINES, default="mysql")
    ap.add_argument("--duration", type=int, default=150, help="seconds (with --until-scenario-end, the maximum)")
    ap.add_argument("--until-scenario-end", action="store_true",
                    help="stop 30s after 'scenario end' appears in events.log (at most --duration seconds)")
    ap.add_argument("--slow-ms", type=float, default=50.0, help="a success slower than this counts as a slow success")
    ap.add_argument("--timeout", type=float, default=3.0, help="connect and query timeout, in seconds")
    ap.add_argument("--interval", type=float, default=0.02, help="seconds between calls")
    args = ap.parse_args()

    engine = args.db
    if args.until_scenario_end and args.duration == 150:
        args.duration = 1800  # 人が scenario を遅く始めても待つ（最大 30 分）
    breaker = CircuitBreaker(f"hw-disk-{engine}", failure_threshold=5, open_duration=5.0)
    state = {"conn": None}

    def op():
        if state["conn"] is None:
            state["conn"] = connect(engine, args.timeout)
            state["conn"].cursor().execute(DDL[engine])
        try:
            cur = state["conn"].cursor()
            cur.execute(INSERT[engine])
        except Exception:
            try:
                state["conn"].close()
            except Exception:  # noqa: BLE001
                pass
            state["conn"] = None
            raise

    out_dir = LAB_DIR / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"hw-probe-{engine}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    f = path.open("w", newline="", encoding="utf-8")
    w = csv.writer(f)
    w.writerow(["time", "ok", "slow_ok", "fail", "rejected", "p50_ms", "p99_ms", "max_ms", "breaker", "last_error"])

    print(f"{'time':23s} {'ok':>5s} {'slow':>5s} {'fail':>5s} {'rej':>5s} {'p50ms':>8s} {'p99ms':>8s} {'maxms':>8s}  breaker")
    end = time.monotonic() + args.duration
    start_wall = time.time()
    if args.until_scenario_end:
        print(f"(stops 30s after the scenario ends - waiting at most {args.duration}s)")
    while time.monotonic() < end:
        if args.until_scenario_end:
            ended = scenario_ended_since(start_wall)
            if ended is not None:
                end = min(end, time.monotonic() + max(0.0, ended + 30 - time.time()))
        sec_end = time.monotonic() + 1.0
        lat, ok, slow, fail, rej, last_err = [], 0, 0, 0, 0, ""
        while time.monotonic() < sec_end:
            t0 = time.perf_counter()
            try:
                breaker.call(op)
                d = (time.perf_counter() - t0) * 1000
                lat.append(d)
                ok += 1
                slow += d > args.slow_ms
            except CircuitOpenError:
                rej += 1
                time.sleep(0.05)
            except Exception as e:  # noqa: BLE001
                fail += 1
                lat.append((time.perf_counter() - t0) * 1000)
                last_err = f"{type(e).__name__}: {str(e)[:80]}"
            time.sleep(args.interval)
        s = sorted(lat)
        p50 = statistics.median(s) if s else 0
        p99 = s[math.ceil(len(s) * 0.99) - 1] if s else 0  # nearest-rank
        mx = s[-1] if s else 0
        now = datetime.now().isoformat(timespec="milliseconds")
        st = breaker.state
        print(f"{now:23s} {ok:5d} {slow:5d} {fail:5d} {rej:5d} {p50:8.1f} {p99:8.1f} {mx:8.1f}  {st}"
              + (f"  ({last_err})" if last_err else ""), flush=True)
        w.writerow([now, ok, slow, fail, rej, round(p50, 1), round(p99, 1), round(mx, 1), st, last_err])
        f.flush()
    f.close()
    print(f"\nbreaker totals: {breaker.snapshot()}\nresult written: {path}")


if __name__ == "__main__":
    main()
