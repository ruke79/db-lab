// node --test test/ で実行する（外部依存なし）
import { test } from "node:test";
import assert from "node:assert/strict";
import { ConsistentHashRing } from "../src/ring.js";

const S4 = ["shard0", "shard1", "shard2", "shard3"];

test("deterministic", () => {
  const a = new ConsistentHashRing(S4, 150);
  const b = new ConsistentHashRing(S4, 150);
  for (let k = 1; k <= 1000; k++) assert.equal(a.resolve(String(k)), b.resolve(String(k)));
});

test("adding a shard moves the minimum, and only to the new shard", () => {
  const r1 = new ConsistentHashRing(S4, 150);
  const r2 = new ConsistentHashRing([...S4, "shard4"], 150);
  let moved = 0;
  for (let k = 1; k <= 20000; k++) {
    const a = r1.resolve(String(k)), b = r2.resolve(String(k));
    if (a !== b) { moved++; assert.equal(b, "shard4"); }
  }
  assert.ok(moved / 20000 > 0.15 && moved / 20000 < 0.3, `moved ${moved / 200}%`);
});
