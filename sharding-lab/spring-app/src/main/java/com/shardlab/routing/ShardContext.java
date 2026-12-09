package com.shardlab.routing;

/**
 * いま実行中のスレッド（リクエスト）がどのシャードへルーティングされるべきかを保持する。
 * ShardRoutingDataSource.determineCurrentLookupKey() がこの値を読み、
 * 実際のコネクションをどの物理 DB から取るかを決める。
 */
public final class ShardContext {

    private static final ThreadLocal<String> CURRENT_SHARD = new ThreadLocal<>();

    private ShardContext() {}

    public static void set(String shardId) {
        CURRENT_SHARD.set(shardId);
    }

    public static String get() {
        return CURRENT_SHARD.get();
    }

    public static void clear() {
        CURRENT_SHARD.remove();
    }
}
