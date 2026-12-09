import { test } from "node:test";
import assert from "node:assert/strict";
import { CircuitBreaker, CircuitBreakerRegistry, CircuitOpenError, OPEN, CLOSED } from "../src/circuit.js";

const boom = async () => { throw new Error("down"); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

test("opens at the threshold, then rejects immediately", async () => {
  const cb = new CircuitBreaker("s", { failureThreshold: 3, openDurationMs: 200 });
  for (let i = 0; i < 3; i++) await assert.rejects(cb.call(boom));
  await assert.rejects(cb.call(async () => "ok"), CircuitOpenError);
});

test("closes when the half-open trial succeeds", async () => {
  const cb = new CircuitBreaker("s", { failureThreshold: 2, openDurationMs: 120 });
  for (let i = 0; i < 2; i++) await assert.rejects(cb.call(boom));
  await sleep(150);
  assert.equal(await cb.call(async () => "ok"), "ok");
  assert.equal(cb.state, CLOSED);
});

test("breakers are independent per shard", async () => {
  const reg = new CircuitBreakerRegistry({ failureThreshold: 2, openDurationMs: 1000 });
  for (let i = 0; i < 2; i++) await assert.rejects(reg.get("shard2").call(boom));
  assert.equal(reg.get("shard2").state, OPEN);
  assert.equal(await reg.get("shard0").call(async () => "ok"), "ok");
});
