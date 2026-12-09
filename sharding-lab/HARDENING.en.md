# A record of production hardening

A record of filling in, one by one, the items once diagnosed as "fine for learning, short
of production". Each section says **what was wrong, how it was fixed, and what verified
the fix**.

---

## 1. Hardening the router (the snapshot pattern)

**The problem**: in all three languages, a reload updated the fields one at a time. A
reader could catch a **torn combination** mid-reload — `state=CUTOVER` while `ringV2` was
still the previous one. On top of that, files that were valid JSON but inconsistent — an
empty `shards` (caught mid-write), or `DUAL_WRITE` with no v2 — were adopted without any
check.

**The fix**:

- **Swap an immutable snapshot**: bundle `(state, ringV1, ringV2, v1, v2)` into a single
  object or tuple and swap only the reference, atomically. A reader reads the snapshot
  into a local once. (Spring: a `record Snapshot` behind one volatile field; Python: tuple
  assignment; Node: build locally, then publish.)
- **A validation gate**: an empty `shards`, or a file where the state and the rings
  contradict each other, is refused, and the current snapshot stands.
- **Stampede prevention (Spring)**: `AtomicLong.compareAndSet` lets exactly one thread
  reload per polling tick.

**Verification**: actually run in Python — routing survived a file with empty `shards`,
and an inconsistent file was refused. `test_router_state.py` guards against regression.

## 2. The GSI under resharding (a critical bug, fixed)

**The problem**: `gsi.put` used `read_shard(order_id)` only. During DUAL_WRITE the mapping
was written **to the v1 location only**, so a lookup after cutover (which reckons by v2)
could not find it. Worse, the resharding pipeline did not move `order_index` at all.

**The fix**:

- `gsi.put` now uses `write_shards(order_id)` in all three languages. Like order rows, a
  mapping goes to both sides while a move is in progress.
- `resharding/index_migrate.py`: `backfill_index` (copy what moves from the v1 to the v2
  location), `cleanup_index` (delete what is stale by the current ring), and
  `pending_index_repairs` (the gate used by verify).
- Wired into the CLI: `backfill` moves `order_index` after `orders`, `verify` blocks the
  cutover while unrepaired mappings exist, and `cleanup` also clears stale mappings.

**Verification**: from 4 to 5 shards, 3,978/20,000 = 19.9% of order_ids move — the same
pattern as the orders — and what cleanup identifies matches the moved set exactly. Under
dual-write, a mapping is recorded in both locations (with mocked pools).

## 3. The test suite

- `tests/python/` — the ring (determinism, distribution, minimal movement, only ever to
  the new shard), the circuit (opening, half-open, reopening, independence), the router's
  state machine (the `write[0]==read` invariant, refusal of inconsistent files), the GSI
  (round trip, dual-write, repair log), Expand/Contract, and backup consistency.
  **All 42 passing.**
- `node-app/test/` — the built-in node:test runner: ring, circuit, GSI and fence.
  **All 11 passing** (`npm test`, which is `node --test test/*.test.js`).
- `spring-app/src/test/` — JUnit (ring, circuit). **Not run in this environment** because
  of its network restrictions; run `mvn test` locally to confirm.
- The combined runner `./run_tests.sh` is the CI entry point. Without pytest it falls back
  to `tests/python/conftest_lite.py`.

## 4. Verification runners

Scripts that **assert**, against a live environment, what the documents previously only
claimed. Run one and it prints PASS or FAIL.

| Target | Script | What it asserts |
|---|---|---|
| Citus | `citus-lab/scripts/verify.sh` | Three workers, co-location in a single group, **Task Count 1 vs N**, reference tables on every worker, atomic rollback across workers |

Carrying the idea to other topologies, the things worth asserting come down to three:
(1) a placement invariant — a primary and its replica are not on the same node;
(2) replication is actually flowing — the GTID apply state; and
(3) a partial failure is reported as partial — `degraded` says what it should.
A runner's job is to make those three sayable out loud, in whatever commands the topology
needs.

This environment has no cluster, so running the runner itself stays with the reader. What
the code does fix is *what has to be checked before it counts as verified*.

## 5. Observability

**The principle**: count **per shard**, not in aggregate. An aggregate hides the partial
failure where only shard2 slows down.

- Python: `app/metrics.py` (dependency-free Prometheus text) plus `GET /metrics`:
  `shard_requests_total{shard=}`, `shard_errors_total`,
  `shard_query_seconds_bucket` (a histogram), and `circuit_state`
  (0=CLOSED / 1=HALF / 2=OPEN), instrumented at `ShardPools.connection`.
- Node: `GET /metrics` with the same label design (requests, errors, accumulated latency,
  circuit state).
- Spring: rather than adding code, the standard route is documented —
  `spring-boot-starter-actuator` with Micrometer, and either `@Timed` or
  `MeterRegistry.counter("shard.requests", "shard", id)` to keep the same labels.
  (At the time of writing, Maven could not be verified in this environment, so no code was
  added. The build was confirmed later, but the observability code is still unimplemented.)

Suggested alerting thresholds: `circuit_state==2` for one minute; a shard's p99 (from the
histogram) above the SLO; an error rate above 1%.

## 6. Backup and restore (the design changed)

**The first implementation**: `backup_shards.sh`, a per-shard
`mysqldump --single-transaction`. It guaranteed consistency *within* a shard, and
consistency *across* shards was impossible in principle.

**The change of design**: `backup_consistent.py` — a fence plus a simultaneously pinned
snapshot, the way mydumper does it. Writes pause briefly (1-3 seconds), **an MVCC snapshot
is pinned on every shard at the same time**, and then the fence lifts. The dump reads the
pinned snapshot, so it can take minutes without affecting the service.

- The fence is a **lease with a TTL** — if the coordinator dies, it expires by itself and
  the service is never stopped for good.
- The **quiesce check** (comparing `gtid_executed` for stability twice) prevents capturing
  half a transaction.
- All three apps (Python, Node, Spring) honour the fence. If even one ignores it, the
  quiesce check fails and the backup is **aborted** — a safer failure than a quietly
  broken backup.
- `verify_consistency.py` checks cross-shard invariants (orders against order_index) and
  judges whether the backup really is consistent.

**The quantitative result**: the sequential backup produced mismatches in proportion to
the time skew (5 / 25 / 100), and the fenced backup produced none. Details in
[`CONSISTENT_BACKUP.en.md`](./CONSISTENT_BACKUP.en.md).

**What remains**: it is a logical backup, so it is slow at volume (hundreds of GB call for
a physical backup such as XtraBackup). And a client that knows nothing of the fence — a
direct connection that bypasses the app — defeats it entirely.

## 7. Connection pool management

- The pool size became an environment variable, `SHARD_POOL_SIZE` (Python and Node). Total
  connections = **shards x app instances x pool size**. For instance, 5 shards x 10
  instances x 10 is not 500 per shard but **100 per shard and 500 against MySQL overall**.
  Work backwards from MySQL's `max_connections`, leaving headroom, to choose the pool size.
- How the pools are used is observed indirectly through the per-shard requests and latency
  on `/metrics`.
- At larger scale the standard answer is ProxySQL or RDS Proxy between the apps and the
  shards, absorbing the multiplication.

## 8. Schema migrations

- `migrations/NNNN_*.sql` plus `scripts/migrate_schema.py`: each shard carries a
  `schema_migrations` version table, files apply in name order and only when not yet
  applied (idempotent), and `--status` **detects drift** between shards (exit 2 on a
  version mismatch).
- A real bug was caught by a test during development: filtering comments statement by
  statement throws away the whole `-- comment\nALTER ...` chunk, so the ALTER goes missing
  in silence. Fixed by filtering line by line.
- **An online column change goes through the five-stage state machine in
  [`EXPAND_CONTRACT.en.md`](./EXPAND_CONTRACT.en.md)** (expand, dual-write, backfill,
  read-new, contract, with a rollback guaranteed at every stage and 20 tests pinning it
  down). This tool, migrate_schema, is the means of executing the DDL within that.
- ALTERing a large table is a problem outside this tool: it needs an operational procedure
  that applies gh-ost or pt-online-schema-change shard by shard, to keep the lock time
  down.

---

## The honest limits that remain

- Spring: the JUnit tests are not run in this environment (network restrictions); `mvn
  test` locally is required. Starting the app for real is also unverified. The
  observability code is unimplemented — documented only.
- The verification runners: the scripts are complete, but running them against a real
  cluster stays in the reader's environment.
- Global backup consistency: solved by changing the design (section 6), though the run
  against a real MySQL is unverified.
- For all of that, the purpose of this repository is still **learning, and the ability to
  evaluate tools**.
