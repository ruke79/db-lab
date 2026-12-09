// 書き込みフェンス — Python app/fence.py の Node への移植。
// バックアップコーディネータがスナップショットを固定する短い瞬間だけ書き込みを止める（読み取りは許す）。
// 要となる安全弁: TTL の自動失効 — コーディネータが死んでもサービスが永遠に止まらない。
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_PATH = path.resolve(__dirname, "../../config/fence_state.json");

export class WriteFenced extends Error {
  constructor(retryAfter, fenceId) {
    super(`backup snapshot in progress (fence=${fenceId}); retry in ${retryAfter.toFixed(1)}s`);
    this.name = "WriteFenced";
    this.retryAfter = Math.max(0.1, retryAfter);
    this.fenceId = fenceId;
  }
}

export class WriteFence {
  constructor({ statePath = process.env.FENCE_STATE || DEFAULT_PATH, pollMs = 250 } = {}) {
    this.statePath = statePath;
    this.pollMs = pollMs;
    this.snap = { fenced: false, fenceId: "", expiresAt: 0 };
    this.lastCheck = 0;
    this.mtime = null;
  }

  #maybeReload() {
    const now = Date.now();
    if (now - this.lastCheck < this.pollMs) return;
    this.lastCheck = now;
    let stat;
    try {
      stat = fs.statSync(this.statePath);
    } catch {
      this.snap = { fenced: false, fenceId: "", expiresAt: 0 };
      this.mtime = null;
      return;
    }
    if (stat.mtimeMs === this.mtime) return;
    let raw;
    try {
      raw = JSON.parse(fs.readFileSync(this.statePath, "utf8"));
    } catch {
      return; // コーディネータが書き込み中 -> 次のポーリングで再試行
    }
    this.mtime = stat.mtimeMs;
    this.snap = {
      fenced: Boolean(raw.fenced),
      fenceId: String(raw.fence_id ?? ""),
      expiresAt: Number(raw.expires_at ?? 0) * 1000, // Python 側は秒単位
    };
  }

  isFenced() {
    this.#maybeReload();
    const { fenced, expiresAt } = this.snap;
    return fenced && Date.now() < expiresAt; // ★ 失効したフェンスは無視する
  }

  check() {
    this.#maybeReload();
    const { fenced, fenceId, expiresAt } = this.snap;
    if (!fenced) return;
    const remaining = (expiresAt - Date.now()) / 1000;
    if (remaining <= 0) return; // 失効 -> 通過
    throw new WriteFenced(remaining, fenceId);
  }

  info() {
    this.#maybeReload();
    const { fenced, fenceId, expiresAt } = this.snap;
    const active = fenced && Date.now() < expiresAt;
    return {
      fenced: active,
      fenceId: active ? fenceId : null,
      expiresInSeconds: active ? Math.round((expiresAt - Date.now()) / 100) / 10 : 0,
      staleFencePresent: fenced && !active,
    };
  }
}

export const FENCE = new WriteFence();
