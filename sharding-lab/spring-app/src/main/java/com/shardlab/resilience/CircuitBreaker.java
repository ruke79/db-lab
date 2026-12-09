package com.shardlab.resilience;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.Supplier;

/**
 * シャードごとのサーキットブレーカ。（Python app/circuit.py, Node src/circuit.js と同じ規則）
 *
 * <p>なぜ必要か:
 * シャードが「死ぬ」ことより、「死なずに遅くなる」ことのほうがはるかに危険だ。
 * 死んでいればコネクションは即座に拒否されるが、止まっているとすべてのリクエストが
 * タイムアウトまで待つ。その間 Tomcat のワーカスレッドとコネクションがそのシャードに縛られ、
 * やがて<b>無事な残りのシャードへのリクエストまで処理する余力がなくなる。</b>
 * シャード 1 つの障害が全体障害に広がる典型的な経路だ。
 *
 * <pre>
 *   CLOSED ──(連続失敗 N 回)──> OPEN ──(待ち時間の経過)──> HALF_OPEN
 *      ^                                                     │
 *      └──────────(試験呼び出しが成功)───────────────────────┘
 * </pre>
 */
public class CircuitBreaker {

    public static final String CLOSED = "CLOSED";
    public static final String OPEN = "OPEN";
    public static final String HALF_OPEN = "HALF_OPEN";

    private final String shardId;
    private final int failureThreshold;
    private final long openDurationMillis;
    private final int halfOpenMaxCalls;

    private String state = CLOSED;
    private int consecutiveFailures = 0;
    private long openedAt = 0L;
    private int halfOpenCalls = 0;

    private long totalSuccess = 0;
    private long totalFailure = 0;
    private long totalRejected = 0;
    private long openedCount = 0;

    public CircuitBreaker(String shardId, int failureThreshold, long openDurationMillis,
                          int halfOpenMaxCalls) {
        this.shardId = shardId;
        this.failureThreshold = failureThreshold;
        this.openDurationMillis = openDurationMillis;
        this.halfOpenMaxCalls = halfOpenMaxCalls;
    }

    public <T> T call(Supplier<T> action) {
        beforeCall();
        T result;
        try {
            result = action.get();
        } catch (RuntimeException e) {
            onFailure();
            throw e;
        }
        onSuccess();
        return result;
    }

    private synchronized void beforeCall() {
        if (OPEN.equals(state)) {
            long elapsed = System.currentTimeMillis() - openedAt;
            if (elapsed < openDurationMillis) {
                totalRejected++;
                throw new CircuitOpenException(shardId, openDurationMillis - elapsed);
            }
            state = HALF_OPEN;
            halfOpenCalls = 0;
        }
        if (HALF_OPEN.equals(state)) {
            if (halfOpenCalls >= halfOpenMaxCalls) {
                totalRejected++;
                throw new CircuitOpenException(shardId, openDurationMillis);
            }
            halfOpenCalls++;
        }
    }

    private synchronized void onSuccess() {
        totalSuccess++;
        consecutiveFailures = 0;
        if (HALF_OPEN.equals(state)) {
            state = CLOSED;
            halfOpenCalls = 0;
        }
    }

    private synchronized void onFailure() {
        totalFailure++;
        consecutiveFailures++;
        if (HALF_OPEN.equals(state)) {
            state = OPEN;
            openedAt = System.currentTimeMillis();
            halfOpenCalls = 0;
            openedCount++;
        } else if (consecutiveFailures >= failureThreshold) {
            state = OPEN;
            openedAt = System.currentTimeMillis();
            openedCount++;
        }
    }

    public synchronized String state() {
        if (OPEN.equals(state) && System.currentTimeMillis() - openedAt >= openDurationMillis) {
            return HALF_OPEN;
        }
        return state;
    }

    public synchronized Map<String, Object> snapshot() {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("shard", shardId);
        m.put("state", state());
        m.put("consecutiveFailures", consecutiveFailures);
        m.put("totalSuccess", totalSuccess);
        m.put("totalFailure", totalFailure);
        m.put("totalRejected", totalRejected);
        m.put("openedCount", openedCount);
        return m;
    }

    /** サーキットが開いているため、試行せず即座に失敗させた場合 */
    public static class CircuitOpenException extends RuntimeException {
        private final String shardId;

        public CircuitOpenException(String shardId, long retryAfterMillis) {
            super(String.format("circuit for shard '%s' is open; retrying in %.1fs",
                    shardId, retryAfterMillis / 1000.0));
            this.shardId = shardId;
        }

        public String getShardId() {
            return shardId;
        }
    }

    /** ブレーカは必ずシャードごとに独立でなければならない。共有すると 1 つの障害で全体が遮断される。 */
    public static class Registry {
        private final Map<String, CircuitBreaker> breakers = new ConcurrentHashMap<>();
        private final int failureThreshold;
        private final long openDurationMillis;
        private final int halfOpenMaxCalls;

        public Registry(int failureThreshold, long openDurationMillis, int halfOpenMaxCalls) {
            this.failureThreshold = failureThreshold;
            this.openDurationMillis = openDurationMillis;
            this.halfOpenMaxCalls = halfOpenMaxCalls;
        }

        public CircuitBreaker get(String shardId) {
            return breakers.computeIfAbsent(shardId,
                    id -> new CircuitBreaker(id, failureThreshold, openDurationMillis, halfOpenMaxCalls));
        }

        public Map<String, Object> snapshot() {
            Map<String, Object> out = new LinkedHashMap<>();
            breakers.keySet().stream().sorted()
                    .forEach(sid -> out.put(sid, breakers.get(sid).snapshot()));
            return out;
        }
    }
}
