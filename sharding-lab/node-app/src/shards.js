import mysql from "mysql2/promise";
import { CircuitBreakerRegistry } from "./circuit.js";

/**
 * シャードごとのコネクションプール管理 + サーキットブレーカ。
 *
 * mysql2 の createPool は遅延接続なので、まだ起動していない shard4 があっても
 * アプリの起動には支障がない。
 *
 * 第 4 段での変更: クエリ実行をサーキットブレーカで包み、connectTimeout をかける。
 * 止まったシャードへのリクエストがタイムアウトまで待つと、コネクションが縛られ障害が伝播する。
 */
export class ShardPools {
  constructor(shards, {
    // コネクション爆発（N シャード × M インスタンス × プール）の制御: 環境変数で調整する
    connectionLimit = Number(process.env.SHARD_POOL_SIZE || 10),
    connectTimeout = 3000, breakers } = {}) {
    // シャードごとの観測カウンタ（Python metrics.py と同じラベル設計）
    this.metrics = {};
    this.pools = new Map();
    this.breakers = breakers || new CircuitBreakerRegistry();
    for (const shard of shards) {
      this.pools.set(
        shard.id,
        mysql.createPool({
          host: shard.host,
          port: shard.port,
          database: shard.database,
          user: shard.user,
          password: shard.password,
          waitForConnections: true,
          connectionLimit,
          connectTimeout,
        })
      );
    }
  }

  #raw(shardId) {
    const pool = this.pools.get(shardId);
    if (!pool) throw new Error(`unknown shard id: ${shardId}`);
    return pool;
  }

  /** サーキットブレーカで保護された execute */
  async execute(shardId, sql, params = []) {
    return this.#tracked(shardId, () =>
      this.breakers.get(shardId).call(() => this.#raw(shardId).execute(sql, params)));
  }

  /** サーキットブレーカで保護された query */
  async query(shardId, sql) {
    return this.#tracked(shardId, () =>
      this.breakers.get(shardId).call(() => this.#raw(shardId).query(sql)));
  }

  /** シャードごとのリクエスト・エラー・レイテンシの計測（Python metrics.py と同じラベル設計） */
  async #tracked(shardId, fn) {
    const m = (this.metrics[shardId] ??= { requests: 0, errors: 0, totalMs: 0 });
    m.requests++;
    const t0 = Date.now();
    try {
      return await fn();
    } catch (err) {
      m.errors++;
      throw err;
    } finally {
      m.totalMs += Date.now() - t0;
    }
  }

  shardIds() {
    return [...this.pools.keys()];
  }

  async closeAll() {
    await Promise.all([...this.pools.values()].map((p) => p.end()));
  }
}
