#!/usr/bin/env bash
# 複数の mysqld インスタンスで、逐次バックアップとフェンスバックアップを比べて実証する。
# 前提: setup_multi_instance_mysql.sh で 4 台を起動 + config/shards.yml のマッピング + データのシード
set -euo pipefail
cd "$(dirname "$0")/.."
echo "[1] checking the instances"
python3 -c "
import sys; sys.path.insert(0,'.')
from resharding.db import load_shard_registry, connect
reg=load_shard_registry()
for s in reg:
    with connect(s,reg) as c:
        cur=c.cursor(); cur.execute('SELECT @@port, LEFT(@@server_uuid,13), count(*) FROM orders')
        p,u,n=cur.fetchone(); print(f'  {s} :{p} uuid={u} orders={n:,}')
"
echo "[2] running the fenced backup"
python3 scripts/backup_consistent.py --ttl 60 --drain 1 | grep -E "downtime|total|done"
echo "[3] verifying cross-shard consistency"
python3 scripts/verify_consistency.py --backup "$(ls -d backups/consistent-* | tail -1)"
