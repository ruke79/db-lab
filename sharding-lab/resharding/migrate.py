"""
バックフィル: リシャーディングで所属が変わった過去のデータを v1 シャードから v2 シャードへコピーする。

設計上、必ず守らなければならないこと:

1) **id を保存する。**
   対象シャードで AUTO_INCREMENT の新しい id を受け取ってしまうと、アプリや外部システムが
   握っていた注文 id が丸ごと壊れる。id を明示的に指定して INSERT する。

2) **再実行できなければならない（冪等）。**
   バックフィルは途中で失敗しうるし、そのとき最初からやり直せる必要がある。
   ON DUPLICATE KEY UPDATE で、同じ行を何度入れても安全にする。

3) **原本を消さない。**
   コピーだけを行い、削除は cleanup の段へ先送りする。そうであってこそ、CUTOVER 以降に
   問題が起きても、読み取りを v1 へ戻すだけでロールバックできる。

4) **バッチで処理する。**
   数百万行を 1 トランザクションに入れると、ロックとレプリケーション遅延を招く。
"""
from dataclasses import dataclass, field
from typing import Dict, List

from .db import connect, load_shard_registry
from .router import MigrationAwareRouter

_COLUMNS = "id, customer_id, order_date, region, amount, status, created_at"

_UPSERT = f"""
INSERT INTO orders ({_COLUMNS})
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON DUPLICATE KEY UPDATE
    customer_id = VALUES(customer_id),
    order_date  = VALUES(order_date),
    region      = VALUES(region),
    amount      = VALUES(amount),
    status      = VALUES(status),
    created_at  = VALUES(created_at)
"""


@dataclass
class BackfillResult:
    scanned: int = 0
    copied: int = 0
    per_target: Dict[str, int] = field(default_factory=dict)

    def add(self, target: str, n: int = 1):
        self.per_target[target] = self.per_target.get(target, 0) + n
        self.copied += n


def backfill(
    router: MigrationAwareRouter,
    source_shards: List[str],
    batch_size: int = 1000,
    progress_every: int = 50000,
    log=print,
) -> BackfillResult:
    registry = load_shard_registry()
    result = BackfillResult()

    # 対象シャードのコネクションを先に開いて再利用する
    targets = {}
    target_ids = set(router.state.ring_v2.shards)
    try:
        for tid in target_ids:
            ctx = connect(tid, registry)
            targets[tid] = (ctx, ctx.__enter__())

        for src in source_shards:
            log(f"[backfill] scanning {src}...")
            with connect(src, registry) as sconn:
                cur = sconn.cursor()
                # サーバサイドカーソルで大きなテーブルをストリーミングする
                cur.execute(f"SELECT {_COLUMNS} FROM orders ORDER BY id")

                buffers: Dict[str, list] = {tid: [] for tid in target_ids}
                while True:
                    rows = cur.fetchmany(batch_size)
                    if not rows:
                        break
                    for row in rows:
                        result.scanned += 1
                        customer_id = row[1]
                        dst = router.v2_shard(customer_id)
                        if dst == src:
                            continue  # すでに正しい位置にある
                        buffers[dst].append(row)

                    for tid, buf in buffers.items():
                        if buf:
                            _flush(targets[tid][1], buf)
                            result.add(tid, len(buf))
                            buf.clear()

                    if progress_every and result.scanned % progress_every < batch_size:
                        log(f"  ... scanned {result.scanned:,} / copied {result.copied:,}")

                cur.close()

        log(f"[backfill] done: scanned {result.scanned:,} / copied {result.copied:,}")
        for tid, n in sorted(result.per_target.items()):
            log(f"  -> {tid}: {n:,} received")
    finally:
        for ctx, _conn in targets.values():
            ctx.__exit__(None, None, None)

    return result


def _flush(conn, rows: list) -> None:
    cur = conn.cursor()
    cur.executemany(_UPSERT, rows)
    conn.commit()
    cur.close()


def cleanup_stale(
    router: MigrationAwareRouter,
    shards: List[str],
    batch_size: int = 1000,
    log=print,
) -> Dict[str, int]:
    """
    COMPLETED 以降にのみ実行する。v2 基準でこのシャードにあってはならない行を削除する。
    （バックフィルが既にコピーしてあるので、データの喪失ではない）
    """
    registry = load_shard_registry()
    deleted: Dict[str, int] = {}

    for sid in shards:
        to_delete = []
        with connect(sid, registry) as conn:
            cur = conn.cursor()
            cur.execute("SELECT id, customer_id FROM orders")
            for row_id, customer_id in cur.fetchall():
                if router.v2_shard(customer_id) != sid:
                    to_delete.append(row_id)
            cur.close()

            if to_delete:
                dcur = conn.cursor()
                for i in range(0, len(to_delete), batch_size):
                    chunk = to_delete[i : i + batch_size]
                    placeholders = ",".join(["%s"] * len(chunk))
                    dcur.execute(f"DELETE FROM orders WHERE id IN ({placeholders})", chunk)
                conn.commit()
                dcur.close()

        deleted[sid] = len(to_delete)
        log(f"[cleanup] {sid}: deleted {len(to_delete):,}")

    return deleted
