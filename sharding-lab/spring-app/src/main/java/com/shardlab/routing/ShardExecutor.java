package com.shardlab.routing;

import com.shardlab.resilience.CircuitBreaker;

import java.util.function.Supplier;

/**
 * try/finally で ShardContext を安全に設定・解除するためのユーティリティ。
 *
 * 注意: Runnable のオーバーロードは置かない。
 * runOn(String, Supplier&lt;T&gt;) と runOn(String, Runnable) を併置すると、
 * `() -> jdbcTemplate.update(...)` のように値を返す式ラムダが
 * 両方のオーバーロードに適用できてしまい、コンパイル段階で曖昧性エラーになる。
 */
public final class ShardExecutor {

    private ShardExecutor() {}

    public static <T> T runOn(String shardId, Supplier<T> action) {
        ShardContext.set(shardId);
        try {
            return action.get();
        } finally {
            ShardContext.clear();
        }
    }

    /**
     * サーキットブレーカで保護された実行。
     * 死んだシャードへは試行すらせず即座に失敗させ、障害をそのシャードに閉じ込める。
     */
    public static <T> T runOn(String shardId, CircuitBreaker.Registry breakers, Supplier<T> action) {
        return breakers.get(shardId).call(() -> runOn(shardId, action));
    }
}
