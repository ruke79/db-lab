# Failure scenarios: prevention, occurrence, recovery

The real value of sharding is not performance but **failure isolation**. Under the
first-stage partitioning, one dead database kills everything; under sharding, only 1/N
should die.

This document verifies whether that is actually true, and looks for **the conditions
under which it is not**.

```bash
./scripts/apply_repair_log_schema.sh   # apply the repair-log table (once)
./tests/run_scenarios.sh               # verify every scenario automatically
./chaos/inject.sh status               # check the state of the shards
```

---

## Prevention

### P1. Connection timeouts — without them, failure always propagates

With no timeout, a request sent to a stalled shard waits forever. Worker threads and
connections stay tied up, and eventually **even requests bound for healthy shards cannot
be served.**

| Implementation | Setting |
|---|---|
| Python | `connection_timeout=3` |
| Node | `connectTimeout: 3000` |
| Spring | `HikariConfig.connectionTimeout=3000` |

### P2. A circuit breaker per shard — confining the failure to that shard

Timeouts alone are not enough. Hundreds of requests per second each waiting three seconds
still exhausts the resources. The circuit breaker decides "this shard is dead" and
**fails immediately without even trying**.

```
CLOSED ──(5 failures in a row)──> OPEN ──(10 seconds pass)──> HALF_OPEN
   ^                                                              │
   └──────────(the trial call succeeds)───────────────────────────┘
```

**The breaker must be independent per shard.** Share one and a single shard's failure
blocks everything. All three implementations have a `Registry` holding a per-shard
instance, and the verification confirmed that `shard0` stays `CLOSED` while `shard2` is
`OPEN`.

### P3. The health check must report a partial failure as partial

The most common mistake: `/health` returning a whole-service `DOWN` because one shard
died.

The load balancer then **removes every healthy app instance.** One shard's failure leaves
5 customers out of 5 unserved — self-inflicted amplification.

```json
{
  "status": "UP",
  "degraded": true,
  "healthyShards": "4/5",
  "shards": { "shard0": "UP", "shard2": "DOWN (OperationalError)" }
}
```

The app stays `UP` and signals the partial failure through the `degraded` flag.

### P4. The dual-write repair log — preventing data loss

What should happen when the secondary shard dies during resharding's `DUAL_WRITE` window?

| Choice | Result |
|---|---|
| (A) Fail the whole request | The data is safe, but **availability halves for no reason other than a resharding being in progress** |
| (B) Write only the primary, record the gap, repair later | Availability is kept, with eventual consistency |

This lab takes **(B)**. The fact that a write did not land is recorded in the primary
shard's `dual_write_repair_log`. The record lives on the primary **so as not to introduce
another point of failure** — a write has just succeeded there, so it is known to be
alive.

While unrepaired entries remain, the two rings hold different data, so `verify` sees them
and **blocks the cutover**.

---

## Occurrence

`./chaos/inject.sh` injects three kinds of failure, and the three differ **in how
dangerous they are**:

| Command | Symptom | Danger |
|---|---|---|
| `kill` | Connections refused immediately | Low — the app notices at once |
| `freeze` | TCP connects but nothing answers | **High** — everything waits for the timeout. This is the real reason a circuit breaker exists |
| `partition` | Packets are dropped | High |

### F1. One shard stops — failure isolation

```bash
./chaos/inject.sh kill shard2
```

Expected:

- Only the customers that shard2 serves fail
- **Customers served by other shards are fine** — this is why sharding exists
- The health check reports `degraded: true`, not a whole-service DOWN

### F2. Repeated failures — the circuit opens

Once failures accumulate, the circuit opens and subsequent requests must fail in **under
a second**. If they fail slowly, the circuit is not working, and the failure is about to
spread.

### F4. The secondary shard fails during dual-write

```bash
python3 -m resharding.cli begin-dual-write --add-shard shard4
./chaos/inject.sh kill shard4
```

Expected:

- The write **succeeds** (availability is kept)
- Entries pile up in the repair log
- `verify` refuses the cutover

---

## Recovery

### R1. The shard returns — the circuit closes by itself

```bash
./chaos/inject.sh restore shard1
```

After `open_duration` (10 seconds) it becomes `HALF_OPEN`, and a successful trial call
returns it to `CLOSED`. **No manual intervention.**

If the trial call fails it goes back to `OPEN` and the wait resets — so that traffic is
not poured onto a shard that has not actually recovered.

### R2. Replaying the repair log

```bash
python3 -m resharding.cli repair
```

It reads the original from the primary shard, copies it to the target shard, and stamps
`repaired_at`. If the target is still dead, the entry stays as a failure and the command
can simply be rerun after recovery — reruns are safe.

### R3. Rolling the resharding back

If the new shard turns out to be a problem while in `CUTOVER`:

```bash
python3 -m resharding.cli rollback
```

Since v1 stayed current throughout, the return is immediate and needs **no data
recovery**.

---

## What this design still does not prevent (the honest limits)

### A circuit breaker cannot catch "slow success"

The current implementation counts only thrown exceptions as failures. A shard that *does*
answer but takes five seconds never opens the circuit, and keeps consuming resources.
Production needs a latency-based criterion as well — open when p99 crosses a threshold,
for instance.

### The repair log itself can be lost

If the app dies right after the write to the primary but **before the repair log is
written**, that record is gone. The complete answer is to put the order INSERT and the
repair-log INSERT in **one transaction** — possible, since both live on the primary shard;
this lab runs in autocommit and does not do it. More robustly, use the transactional
outbox pattern with CDC.

### There is no alternative for read failures

When a shard dies, the customers it serves **cannot read either**, because this lab has no
replicas. Real deployments give each shard a read replica and fail over by promoting it
when the primary dies. That is outside this lab's scope.

### It assumes a single app instance

The circuit breaker's state lives **only in the app instance's memory**. With several
instances, each learns separately, so the first few failures happen once per instance.
