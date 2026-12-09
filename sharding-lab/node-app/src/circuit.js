/**
 * シャードごとのサーキットブレーカ。（Python app/circuit.py と同じ規則）
 *
 * なぜ必要か:
 * シャードが「死ぬ」ことより、「死なずに遅くなる」ことのほうがはるかに危険だ。
 * 死んでいればコネクションは即座に拒否されるが、止まっているとすべてのリクエストが
 * タイムアウトまで待つ。その間コネクションとイベントループの作業がそのシャードに縛られ、
 * やがて無事な残りのシャードへのリクエストまで処理できなくなる。
 * シャード 1 つの障害が全体障害に広がる典型的な経路だ。
 *
 *   CLOSED ──(連続失敗 N 回)──> OPEN ──(待ち時間の経過)──> HALF_OPEN
 *      ^                                                     │
 *      └──────────(試験呼び出しが成功)───────────────────────┘
 */
export const CLOSED = "CLOSED";
export const OPEN = "OPEN";
export const HALF_OPEN = "HALF_OPEN";

export class CircuitOpenError extends Error {
  constructor(shardId, retryAfterMs) {
    super(`circuit for shard '${shardId}' is open; retrying in ${(retryAfterMs / 1000).toFixed(1)}s`);
    this.name = "CircuitOpenError";
    this.shardId = shardId;
    this.retryAfterMs = retryAfterMs;
  }
}

export class CircuitBreaker {
  constructor(shardId, { failureThreshold = 5, openDurationMs = 10000, halfOpenMaxCalls = 1 } = {}) {
    this.shardId = shardId;
    this.failureThreshold = failureThreshold;
    this.openDurationMs = openDurationMs;
    this.halfOpenMaxCalls = halfOpenMaxCalls;

    this._state = CLOSED;
    this._consecutiveFailures = 0;
    this._openedAt = 0;
    this._halfOpenCalls = 0;

    this.totalSuccess = 0;
    this.totalFailure = 0;
    this.totalRejected = 0;
    this.openedCount = 0;
  }

  async call(fn) {
    this.#beforeCall();
    try {
      const result = await fn();
      this.#onSuccess();
      return result;
    } catch (err) {
      if (err instanceof CircuitOpenError) throw err;
      this.#onFailure();
      throw err;
    }
  }

  #beforeCall() {
    if (this._state === OPEN) {
      const elapsed = Date.now() - this._openedAt;
      if (elapsed < this.openDurationMs) {
        this.totalRejected++;
        throw new CircuitOpenError(this.shardId, this.openDurationMs - elapsed);
      }
      this._state = HALF_OPEN;
      this._halfOpenCalls = 0;
    }

    if (this._state === HALF_OPEN) {
      if (this._halfOpenCalls >= this.halfOpenMaxCalls) {
        this.totalRejected++;
        throw new CircuitOpenError(this.shardId, this.openDurationMs);
      }
      this._halfOpenCalls++;
    }
  }

  #onSuccess() {
    this.totalSuccess++;
    this._consecutiveFailures = 0;
    if (this._state === HALF_OPEN) {
      this._state = CLOSED;
      this._halfOpenCalls = 0;
    }
  }

  #onFailure() {
    this.totalFailure++;
    this._consecutiveFailures++;

    if (this._state === HALF_OPEN) {
      this._state = OPEN;
      this._openedAt = Date.now();
      this._halfOpenCalls = 0;
      this.openedCount++;
    } else if (this._consecutiveFailures >= this.failureThreshold) {
      this._state = OPEN;
      this._openedAt = Date.now();
      this.openedCount++;
    }
  }

  get state() {
    if (this._state === OPEN && Date.now() - this._openedAt >= this.openDurationMs) {
      return HALF_OPEN;
    }
    return this._state;
  }

  snapshot() {
    return {
      shard: this.shardId,
      state: this.state,
      consecutiveFailures: this._consecutiveFailures,
      totalSuccess: this.totalSuccess,
      totalFailure: this.totalFailure,
      totalRejected: this.totalRejected,
      openedCount: this.openedCount,
    };
  }
}

/** ブレーカは必ずシャードごとに独立でなければならない。共有すると 1 つの障害で全体が遮断される。 */
export class CircuitBreakerRegistry {
  constructor(options = {}) {
    this.options = options;
    this.breakers = new Map();
  }

  get(shardId) {
    let b = this.breakers.get(shardId);
    if (!b) {
      b = new CircuitBreaker(shardId, this.options);
      this.breakers.set(shardId, b);
    }
    return b;
  }

  snapshot() {
    const out = {};
    for (const [sid, b] of [...this.breakers.entries()].sort()) out[sid] = b.snapshot();
    return out;
  }
}
