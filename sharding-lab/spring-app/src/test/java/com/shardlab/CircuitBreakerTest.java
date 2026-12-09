package com.shardlab;

import com.shardlab.resilience.CircuitBreaker;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class CircuitBreakerTest {

    @Test
    void opensAndRejectsFast() {
        var cb = new CircuitBreaker("s", 3, 300L, 1);
        for (int i = 0; i < 3; i++) {
            assertThrows(RuntimeException.class, () -> cb.call(() -> { throw new RuntimeException("down"); }));
        }
        assertThrows(CircuitBreaker.CircuitOpenException.class, () -> cb.call(() -> "ok"));
    }

    @Test
    void halfOpenRecovers() throws InterruptedException {
        var cb = new CircuitBreaker("s", 2, 120L, 1);
        for (int i = 0; i < 2; i++) {
            assertThrows(RuntimeException.class, () -> cb.call(() -> { throw new RuntimeException("x"); }));
        }
        Thread.sleep(150);
        assertEquals("ok", cb.call(() -> "ok"));
        assertEquals(CircuitBreaker.CLOSED, cb.state());
    }

    @Test
    void registryIsolatesShards() {
        var reg = new CircuitBreaker.Registry(2, 1000L, 1);
        for (int i = 0; i < 2; i++) {
            assertThrows(RuntimeException.class,
                    () -> reg.get("shard2").call(() -> { throw new RuntimeException("x"); }));
        }
        assertEquals(CircuitBreaker.OPEN, reg.get("shard2").state());
        assertEquals("ok", reg.get("shard0").call(() -> "ok"));
    }
}
