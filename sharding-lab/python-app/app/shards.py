"""
シャードごとのコネクションプール管理 + サーキットブレーカ。

第 3 段での変更: プールを**遅延生成**する。
  リシャーディング前は shard4 がまだ存在しないことがあり、起動時に全シャードへ接続を
  試みるとアプリがそもそも立ち上がらない。実際にトラフィックが向く時点でプールを作る。

第 4 段での変更: コネクション取得を**サーキットブレーカで包み、タイムアウトをかける**。
  死んだシャードへのリクエストがタイムアウトまで待つと、ワーカとコネクションが縛られ、
  やがて無事なシャードへのリクエストまで受けられなくなる（障害の伝播）。
  サーキットが開けば試行すらせず即座に失敗させ、障害をそのシャードに閉じ込める。
"""
import threading
from contextlib import contextmanager
from typing import Dict, List

from mysql.connector import pooling

import os

from .circuit import CircuitBreakerRegistry
from .metrics import METRICS
from .config import ShardDef


class ShardPools:
    def __init__(
        self,
        shards: List[ShardDef],
        # コネクション爆発（N シャード × M インスタンス × プール）の制御: 環境変数で調整できる
        pool_size: int = int(os.getenv("SHARD_POOL_SIZE", "10")),
        connect_timeout: int = 3,
        breakers: CircuitBreakerRegistry = None,
    ):
        self._defs: Dict[str, ShardDef] = {s.id: s for s in shards}
        self._pools: Dict[str, pooling.MySQLConnectionPool] = {}
        self._lock = threading.Lock()
        self._pool_size = pool_size
        self._connect_timeout = connect_timeout
        self.breakers = breakers or CircuitBreakerRegistry()

    def _pool(self, shard_id: str) -> pooling.MySQLConnectionPool:
        pool = self._pools.get(shard_id)
        if pool is not None:
            return pool

        with self._lock:
            pool = self._pools.get(shard_id)
            if pool is not None:
                return pool

            shard = self._defs.get(shard_id)
            if shard is None:
                raise KeyError(f"unknown shard id: {shard_id}")

            pool = pooling.MySQLConnectionPool(
                pool_name=f"pool-{shard.id}",
                pool_size=self._pool_size,
                host=shard.host,
                port=shard.port,
                database=shard.database,
                user=shard.user,
                password=shard.password,
                autocommit=True,
                # タイムアウトが無いと、止まったシャードで無限に待つ
                connection_timeout=self._connect_timeout,
            )
            self._pools[shard_id] = pool
            return pool

    @contextmanager
    def connection(self, shard_id: str):
        """
        指定した物理シャードからコネクションを借りる。
        コネクション取得そのものをサーキットブレーカで包む — 死んだシャードでは即座に失敗する。
        """
        breaker = self.breakers.get(shard_id)
        METRICS.inc("shard_requests_total", shard=shard_id)
        with METRICS.timed("shard_query_seconds", shard=shard_id):
            conn = breaker.call(lambda: self._pool(shard_id).get_connection())
            try:
                yield conn
            except Exception:
                METRICS.inc("shard_errors_total", shard=shard_id)
                breaker._on_failure()
                raise
            finally:
                try:
                    conn.close()  # プールへ返却
                except Exception:
                    pass

    def shard_ids(self) -> List[str]:
        return list(self._defs.keys())
