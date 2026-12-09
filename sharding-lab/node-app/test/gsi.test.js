import { test } from "node:test";
import assert from "node:assert/strict";
import { GlobalSecondaryIndex } from "../src/gsi.js";
import { ConsistentHashRing } from "../src/ring.js";

function fakePool() {
  const stores = {}; const dead = new Set();
  return {
    stores, dead,
    async execute(sid, sql, params) {
      if (dead.has(sid)) throw new Error("down");
      const st = (stores[sid] ??= { map: {}, repairs: [] });
      if (sql.includes("INSERT INTO order_index")) { st.map[params[0]] = params[1]; return [{}]; }
      if (sql.includes("SELECT customer_id"))
        return [params[0] in st.map ? [{ customer_id: st.map[params[0]] }] : []];
      if (sql.includes("index_repair_log") && sql.includes("INSERT")) { st.repairs.push(params); return [{}]; }
      return [[]];
    },
    async query() { return [[]]; },
  };
}
const r1 = new ConsistentHashRing(["shard0","shard1","shard2","shard3"], 150);
const r2 = new ConsistentHashRing(["shard0","shard1","shard2","shard3","shard4"], 150);
const dualRouter = {
  readShard: (k) => r1.resolve(String(k)),
  writeShards: (k) => { const a=r1.resolve(String(k)), b=r2.resolve(String(k)); return a===b?[a]:[a,b]; },
  activeShards: () => ["shard0","shard1","shard2","shard3"],
};

test("during dual-write the mapping is written to both locations", async () => {
  const pool = fakePool();
  const gsi = new GlobalSecondaryIndex(pool, dualRouter);
  let moved = 1; while (dualRouter.writeShards(moved).length !== 2) moved++;
  const [a, b] = dualRouter.writeShards(moved);
  await gsi.put(moved, 1, "x");
  assert.equal(pool.stores[a].map[moved], 1);
  assert.equal(pool.stores[b].map[moved], 1);
});

test("mapping shard down -> repair log lands on the order shard", async () => {
  const pool = fakePool();
  const steady = { ...dualRouter, writeShards: (k) => [r1.resolve(String(k))] };
  const gsi = new GlobalSecondaryIndex(pool, steady);
  const target = gsi.mappingShard(300);
  pool.dead.add(target);
  assert.equal(await gsi.put(300, 7, "orderShard"), target);
  assert.equal(pool.stores["orderShard"].repairs.length, 1);
});
