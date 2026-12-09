package com.shardlab;

import com.shardlab.routing.ConsistentHashRing;
import org.junit.jupiter.api.Test;

import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/** mvn test で実行する。（この環境ではネットワーク制約により未実行 — ローカルで確認すること） */
class ConsistentHashRingTest {

    private static final List<String> S4 = List.of("shard0", "shard1", "shard2", "shard3");

    @Test
    void deterministic() {
        var a = new ConsistentHashRing(S4, 150);
        var b = new ConsistentHashRing(S4, 150);
        for (int k = 1; k <= 1000; k++) {
            assertEquals(a.resolve(String.valueOf(k)), b.resolve(String.valueOf(k)));
        }
    }

    @Test
    void minimalMovementOnAdd_andOnlyToNewShard() {
        var r1 = new ConsistentHashRing(S4, 150);
        var r2 = new ConsistentHashRing(List.of("shard0","shard1","shard2","shard3","shard4"), 150);
        int moved = 0;
        for (int k = 1; k <= 20000; k++) {
            String a = r1.resolve(String.valueOf(k));
            String b = r2.resolve(String.valueOf(k));
            if (!a.equals(b)) { moved++; assertEquals("shard4", b); }
        }
        double rate = moved / 20000.0;
        assertTrue(rate > 0.15 && rate < 0.30, "move rate " + rate);
    }

    @Test
    void emptyRingThrows() {
        var r = new ConsistentHashRing(List.of(), 150);
        assertThrows(IllegalStateException.class, () -> r.resolve("1"));
    }
}
