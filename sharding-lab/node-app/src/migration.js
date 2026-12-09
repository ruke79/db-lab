import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import { ConsistentHashRing } from "./ring.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_STATE_PATH = path.resolve(__dirname, "..", "..", "config", "migration_state.json");

// 状態の名前（resharding/state.py と必ず一致していなければならない）
export const STEADY = "STEADY";
export const DUAL_WRITE = "DUAL_WRITE";
export const VERIFIED = "VERIFIED";
export const CUTOVER = "CUTOVER";
export const COMPLETED = "COMPLETED";

const READ_FROM_V2 = new Set([CUTOVER, COMPLETED]);
const WRITE_BOTH = new Set([DUAL_WRITE, VERIFIED, CUTOVER]);

/**
 * マイグレーションを認識するルータ。
 *
 * コーディネータ CLI が config/migration_state.json を書き換えたら、アプリは再起動なしで追従する。
 * 無停止リシャーディングなのに、状態を変えるたびにアプリを落とすのでは意味がないからだ。
 *
 * readShard(key)   : 読むときに見るべきシャード（常に 1 つ）
 * writeShards(key) : 書くときに記録すべきシャードの一覧（1 つまたは 2 つ）
 *
 * writeShards[0] は常に readShard と同じ。
 * INSERT のときこのシャードで AUTO_INCREMENT の id を作り、残りへ複製するからであり、
 * 今書いたデータをすぐ読むときに必ず見つけられなければならないからだ。
 */
export class MigrationAwareRouter {
  constructor({ statePath, pollIntervalMs = 2000, fallbackShards = [], fallbackVnodes = 150 } = {}) {
    this.statePath = process.env.MIGRATION_STATE || statePath || DEFAULT_STATE_PATH;
    this.pollIntervalMs = pollIntervalMs;
    this.fallbackShards = fallbackShards;
    this.fallbackVnodes = fallbackVnodes;

    this.state = STEADY;
    this.ringV1 = null;
    this.ringV2 = null;
    this.v1Shards = [];
    this.v2Shards = [];
    this.lastModified = null;
    this.lastCheck = 0;

    this.#reload(true);
  }

  readShard(key) {
    this.#maybeReload();
    if (READ_FROM_V2.has(this.state) && this.ringV2) {
      return this.ringV2.resolve(String(key));
    }
    return this.ringV1.resolve(String(key));
  }

  writeShards(key) {
    this.#maybeReload();
    const primary = this.readShard(key);
    if (!WRITE_BOTH.has(this.state) || !this.ringV2) return [primary];

    const other = READ_FROM_V2.has(this.state) ? this.ringV1 : this.ringV2;
    const secondary = other.resolve(String(key));
    return secondary === primary ? [primary] : [primary, secondary];
  }

  /** いまトラフィックを受けているシャードの一覧 */
  activeShards() {
    this.#maybeReload();
    return this.v2Shards.length ? this.v2Shards : this.v1Shards;
  }

  info() {
    this.#maybeReload();
    return {
      state: this.state,
      ringV1: this.v1Shards,
      ringV2: this.v2Shards.length ? this.v2Shards : null,
      readsFrom: READ_FROM_V2.has(this.state) ? "ring_v2" : "ring_v1",
      dualWrite: WRITE_BOTH.has(this.state) && this.ringV2 !== null,
    };
  }

  #maybeReload() {
    const now = Date.now();
    if (now - this.lastCheck < this.pollIntervalMs) return;
    this.lastCheck = now;
    this.#reload(false);
  }

  #reload(force) {
    let stat;
    try {
      stat = fs.statSync(this.statePath);
    } catch {
      if (force) this.#applyFallback();
      return;
    }

    const mtime = stat.mtimeMs;
    if (!force && mtime === this.lastModified) return;

    let raw;
    try {
      raw = JSON.parse(fs.readFileSync(this.statePath, "utf8"));
    } catch {
      // コーディネータがファイルを書き込み中かもしれない -> 次のポーリングで再試行
      return;
    }

    // すべてローカルに作って検証したあと反映する。何が失敗しても既存の状態を保つ。
    const newState = raw.state || STEADY;
    const v1s = raw.ring_v1?.shards ?? [];
    if (v1s.length === 0) return; // 有効な JSON だが中身が無い -> 既存を保つ
    const newR1 = new ConsistentHashRing([...v1s], raw.ring_v1.virtual_nodes ?? 150);

    let v2s = [];
    let newR2 = null;
    if (raw.ring_v2) {
      v2s = raw.ring_v2.shards ?? [];
      if (v2s.length === 0) return;
      newR2 = new ConsistentHashRing([...v2s], raw.ring_v2.virtual_nodes ?? 150);
    }
    const needV2 = ["DUAL_WRITE", "VERIFIED", "CUTOVER", "COMPLETED"].includes(newState);
    if (needV2 && newR2 === null && newState !== "COMPLETED") return; // 矛盾したファイルは拒否
    if (["CUTOVER"].includes(newState) && newR2 === null) return;

    this.lastModified = mtime;
    this.state = newState;
    this.v1Shards = [...v1s];
    this.ringV1 = newR1;
    this.v2Shards = [...v2s];
    this.ringV2 = newR2;
  }

  #applyFallback() {
    if (!this.fallbackShards.length) {
      throw new Error(`migration_state.json not found and no fallback shard list given: ${this.statePath}`);
    }
    this.state = STEADY;
    this.v1Shards = [...this.fallbackShards];
    this.ringV1 = new ConsistentHashRing(this.v1Shards, this.fallbackVnodes);
    this.v2Shards = [];
    this.ringV2 = null;
  }
}
