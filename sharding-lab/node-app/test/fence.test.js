import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { WriteFence, WriteFenced } from "../src/fence.js";

const tmp = () => path.join(fs.mkdtempSync(path.join(os.tmpdir(), "fence-")), "f.json");
const writeFence = (p, { fenced, id = "t", ttlSec }) =>
  fs.writeFileSync(p, JSON.stringify({
    fenced, fence_id: id, issued_at: Date.now() / 1000,
    expires_at: Date.now() / 1000 + ttlSec,
  }));

test("passes through when no fence is set", () => {
  const f = new WriteFence({ statePath: tmp(), pollMs: 1 });
  f.check();
});

test("raises WriteFenced while fenced", () => {
  const p = tmp();
  writeFence(p, { fenced: true, ttlSec: 5 });
  const f = new WriteFence({ statePath: p, pollMs: 1 });
  assert.throws(() => f.check(), WriteFenced);
});

test("★ passes automatically once the TTL expires (guards against a dead coordinator)", () => {
  const p = tmp();
  writeFence(p, { fenced: true, ttlSec: -1 }); // すでに失効したフェンス
  const f = new WriteFence({ statePath: p, pollMs: 1 });
  f.check(); // 例外が出てはいけない — サービスが永久に止まることはない
  assert.equal(f.info().staleFencePresent, true);
  assert.equal(f.info().fenced, false);
});

test("a corrupted JSON file keeps the existing state", () => {
  const p = tmp();
  writeFence(p, { fenced: true, ttlSec: 5 });
  const f = new WriteFence({ statePath: p, pollMs: 1 });
  assert.throws(() => f.check(), WriteFenced);
  fs.writeFileSync(p, "{ broken");       // コーディネータが書き込み中という状況
  fs.utimesSync(p, new Date(), new Date());
  assert.throws(() => f.check(), WriteFenced); // フェンスは保たれたまま（安全側）
});
