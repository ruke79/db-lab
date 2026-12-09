package com.shardlab.routing;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.List;
import java.util.NavigableMap;
import java.util.TreeMap;

/**
 * 仮想ノードを使う Consistent Hashing のリング。
 * 物理シャードが追加・削除されても、全キーのごく一部だけが再配置されるようにするのが目的
 * （静的 modulo 方式と対比するため、第 3 段のリシャーディング実習で改めて扱う）。
 */
public class ConsistentHashRing {

    private final NavigableMap<Long, String> ring = new TreeMap<>();
    private final int virtualNodesPerShard;

    public ConsistentHashRing(List<String> shardIds, int virtualNodesPerShard) {
        this.virtualNodesPerShard = virtualNodesPerShard;
        for (String shardId : shardIds) {
            addShard(shardId);
        }
    }

    public void addShard(String shardId) {
        for (int i = 0; i < virtualNodesPerShard; i++) {
            long hash = hash(shardId + "#vnode" + i);
            ring.put(hash, shardId);
        }
    }

    public void removeShard(String shardId) {
        ring.entrySet().removeIf(e -> e.getValue().equals(shardId));
    }

    /** リング上でこのキーがルーティングされる物理シャード id を返す */
    public String resolve(String key) {
        if (ring.isEmpty()) {
            throw new IllegalStateException("the shard ring is empty");
        }
        long hash = hash(key);
        var entry = ring.ceilingEntry(hash);
        if (entry == null) {
            // リングの末尾を越えたら先頭（もっとも小さいハッシュ値）へ wrap-around
            entry = ring.firstEntry();
        }
        return entry.getValue();
    }

    /** デバッグ・可視化用: いまリングに登録されている仮想ノードの総数 */
    public int virtualNodeCount() {
        return ring.size();
    }

    /** デバッグ・可視化用: 仮想ノード -> 物理シャードのマッピングのスナップショット */
    public NavigableMap<Long, String> snapshot() {
        return new TreeMap<>(ring);
    }

    private long hash(String input) {
        try {
            MessageDigest md5 = MessageDigest.getInstance("MD5");
            byte[] digest = md5.digest(input.getBytes(StandardCharsets.UTF_8));
            // 先頭 8 バイトを long として使う
            long h = 0;
            for (int i = 0; i < 8; i++) {
                h = (h << 8) | (digest[i] & 0xff);
            }
            return h;
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }
}
