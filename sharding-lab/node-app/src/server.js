/**
 * Express 実装。Spring / Python 実装と同じエンドポイントを提供する。
 * ポート: Spring 8080 / Python 8081 / Node 8082
 */
import express from "express";
import { loadSettings } from "./config.js";
import { CircuitBreakerRegistry } from "./circuit.js";
import { MigrationAwareRouter } from "./migration.js";
import { ShardPools } from "./shards.js";
import { FENCE, WriteFenced } from "./fence.js";
import { GlobalSecondaryIndex } from "./gsi.js";
import { OrderRepository } from "./repository.js";

const settings = loadSettings();
const allShardIds = settings.shards.map((s) => s.id);

// migration_state.json が無ければ shards.yml の一覧へフォールバック（第 2 段との互換）
const router = new MigrationAwareRouter({
  fallbackShards: allShardIds,
  fallbackVnodes: settings.virtualNodes,
});
// サーキットブレーカはシャードごとに独立でなければならない。
// 1 つを共有すると、シャード 1 つの障害で全体が遮断される。
const breakers = new CircuitBreakerRegistry({ failureThreshold: 5, openDurationMs: 10000 });
const pools = new ShardPools(settings.shards, { breakers });
const gsi = new GlobalSecondaryIndex(pools, router);
const repo = new OrderRepository(pools, router, gsi);

const app = express();
app.use(express.json());

// 非同期ハンドラのエラーを express へ渡すラッパ
const wrap = (fn) => (req, res, next) => fn(req, res, next).catch(next);

app.post(
  "/api/orders",
  wrap(async (req, res) => {
    const result = await repo.insert(req.body);
    res.json(result);
  })
);

app.get(
  "/api/orders/customer/:customerId/shard",
  wrap(async (req, res) => {
    const customerId = Number(req.params.customerId);
    res.json({
      customerId,
      shardId: repo.resolveShard(customerId),
      writeShards: repo.writeTargets(customerId),
    });
  })
);

app.get(
  "/api/orders/customer/:customerId",
  wrap(async (req, res) => {
    res.json(await repo.findByCustomerId(Number(req.params.customerId)));
  })
);

// 非シャードキー参照。/api/orders/:id より先に登録しないと :id と誤認される。
app.get(
  "/api/orders/by-order-id/:orderId",
  wrap(async (req, res) => {
    const order = await repo.findByOrderId(Number(req.params.orderId));
    if (!order) {
      return res.status(404).json({ error: "order not found (mapping missing or not yet repaired)" });
    }
    res.json(order);
  })
);

app.get(
  "/api/orders/by-status/:status",
  wrap(async (req, res) => {
    const limit = Number(req.query.limit) || 50;
    res.json(await repo.findByStatusScatter(req.params.status, limit));
  })
);

app.get(
  "/api/orders/:id",
  wrap(async (req, res) => {
    const customerId = Number(req.query.customerId);
    if (!customerId) {
      return res.status(400).json({ error: "the customerId query parameter is required" });
    }
    const order = await repo.findById(customerId, Number(req.params.id));
    if (!order) return res.status(404).json({ error: "Order not found" });
    res.json(order);
  })
);

app.get(
  "/api/admin/distribution",
  wrap(async (_req, res) => {
    const result = {};
    for (const shardId of router.activeShards()) {
      result[shardId] = await repo.countInShard(shardId);
    }
    res.json(result);
  })
);

/** 現在のリシャーディング状態（コーディネータが変えれば再起動なしで反映される） */
app.get("/api/admin/migration", (_req, res) => {
  res.json(router.info());
});

/** シャードごとのサーキットブレーカの状態 — どのシャードが隔離されたかを確認する */
app.get(
  "/api/admin/index-repairs",
  wrap(async (_req, res) => {
    const out = {};
    for (const sid of router.activeShards()) {
      try {
        out[sid] = await gsi.pendingRepairs(sid);
      } catch (err) {
        out[sid] = `ERROR: ${err.name}`;
      }
    }
    res.json(out);
  })
);

app.post(
  "/api/admin/index-repairs/run",
  wrap(async (_req, res) => {
    res.json(await gsi.repair(router.activeShards()));
  })
);

app.get("/api/admin/fence", (_req, res) => res.json(FENCE.info()));

app.get("/metrics", (_req, res) => {
  // Prometheus テキストフォーマット（Python の /metrics と同じラベル）
  const lines = [];
  for (const [sid, m] of Object.entries(pools.metrics || {})) {
    lines.push(`shard_requests_total{shard="${sid}"} ${m.requests}`);
    lines.push(`shard_errors_total{shard="${sid}"} ${m.errors}`);
    lines.push(`shard_query_ms_sum{shard="${sid}"} ${m.totalMs}`);
  }
  for (const [sid, snap] of Object.entries(breakers.snapshot())) {
    const st = { CLOSED: 0, HALF_OPEN: 1, OPEN: 2 }[snap.state] ?? -1;
    lines.push(`circuit_state{shard="${sid}"} ${st}`);
  }
  res.type("text/plain").send(lines.join("\n") + "\n");
});

app.get("/api/admin/circuits", (_req, res) => {
  res.json(breakers.snapshot());
});

/** シャードごとの未復旧 dual-write 項目数。cutover の前に 0 でなければならない。 */
app.get(
  "/api/admin/repairs",
  wrap(async (_req, res) => {
    const out = {};
    for (const shardId of router.activeShards()) {
      try {
        out[shardId] = await repo.pendingRepairs(shardId);
      } catch (err) {
        out[shardId] = `ERROR: ${err.name}`;
      }
    }
    res.json(out);
  })
);

/**
 * シャードごとの状態を個別に報告する。
 *
 * 重要: シャードが 1 つ死んだからといって全体を DOWN と報告してはいけない。
 * ロードバランサが無事なアプリインスタンスまで全部外してしまい、残りの顧客まで
 * サービスを受けられなくなる。障害を自分で広げることになる。
 */
app.get(
  "/actuator/health",
  wrap(async (_req, res) => {
    const shards = router.activeShards();
    const perShard = {};
    let healthy = 0;
    for (const sid of shards) {
      try {
        await repo.countInShard(sid);
        perShard[sid] = "UP";
        healthy++;
      } catch (err) {
        perShard[sid] = `DOWN (${err.name})`;
      }
    }
    res.json({
      status: healthy > 0 ? "UP" : "DOWN",
      degraded: healthy < shards.length,
      healthyShards: `${healthy}/${shards.length}`,
      shards: perShard,
    });
  })
);

app.use((err, _req, res, _next) => {
  console.error(err);
  res.status(500).json({ error: err.message });
});

const port = process.env.PORT || 8082;
app.listen(port, () => console.log(`sharding-lab (node) listening on ${port}`));

// フェンスはエラーではなくバックプレッシャだ。503 + Retry-After で再試行を促す。
app.use((err, _req, res, next) => {
  if (err instanceof WriteFenced) {
    res.set("Retry-After", String(Math.max(1, Math.ceil(err.retryAfter))));
    return res.status(503).json({
      error: "write_fenced", message: err.message, fenceId: err.fenceId,
    });
  }
  return next(err);
});
