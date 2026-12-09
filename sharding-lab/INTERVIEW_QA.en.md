# Senior interview Q&A — database sharding

Questions and answers grounded in what was **actually built and verified** in this lab
(eight stages plus the hardening pass). Every number in the answers was measured in this
repository.

---

**Q1. On what grounds is a shard key chosen?**

Three things. (1) **Cardinality and distribution** — are the values varied enough, and do
they spread evenly? (2) **Fit with the access pattern** — do most queries carry that key
in their WHERE clause? This lab chose customer_id, which is why "look up one customer's
orders" is always a single shard. (3) **Immutability** — a value that changes causes data
to move every time it does. The thing to watch: **the distribution of rows and the
distribution of load are not the same.** Customers can divide evenly and one enormous
customer can still burn a shard down — a hotspot. So even after choosing the key, QPS and
latency have to be observed per shard.

**Q2. Why consistent hashing? What is the measured difference against plain modulo?**

It is about how much moves when the shard count changes. With `id % N`, changing N changes
nearly every key's remainder — about 80% moves going from 4 shards to 5. Consistent
hashing with 150 virtual nodes moved a measured **19.9% (3,978/20,000)**, and every key
that moved went **only to the new shard** — no pointless reshuffling between existing
shards, which a test asserts. Virtual nodes are the device that evens out the
distribution: without them, a 4-node spread skews badly. With 150, the measured spread
was 18.4-23.7% against a theoretical 20%.

**Q3. What are the stages of a zero-downtime resharding, and why that order?**

STEADY, **DUAL_WRITE** (write to the new location as well), **backfill** (copy the
historical data), **verify** (the consistency gate), **CUTOVER** (switch reads),
**complete** (stop the old writes), **cleanup** (delete the old data). The crux of the
order is **writes first, reads later, deletion last**. Until reads switch, v1 is always
current, so any stage rolls back by reverting the state alone, with no data recovery. The
real point of no return is not complete but **cleanup** — after complete the originals are
still in their old places, leaving room for a manual recovery. In the lab, cleanup's
42,771 deleted rows matched the new shard's intake exactly.

**Q4. What if the secondary shard dies mid dual-write?**

Failing the whole request drops availability "merely because a resharding is in
progress". Instead, the write to the primary counts as a success and the fact that the
other write did not land is recorded in **the primary shard's repair log**, to be replayed
later — eventual consistency. The log lives on the primary because a write has just
succeeded there, so it is known to be alive and no extra point of failure is introduced.
In exchange, verify blocks the cutover while unrepaired entries remain above zero, since
reads must not switch over to an inconsistent state. Measured: 122 entries accumulated
during the outage, then 122 repaired, 0 failed, 0 left.

**Q5. How do you solve a lookup by something other than the shard key — knowing only the order number?**

A global secondary index. Keep a mapping from order_id to customer_id, and **shard that
mapping by order_id as well** (a dedicated database is a single bottleneck; replicating to
every shard explodes the write cost). It looks circular, but the order_id is in hand at
lookup time, so the circle breaks:
`ring(order_id)` gives the mapping's shard, which yields the customer_id, and
`ring(customer_id)` gives the order's shard. It touches exactly **two shards**, regardless
of how many there are. Write atomicity is "the order first, the mapping second, a repair
log on failure" — the reverse creates a mapping with no order behind it, a dangling
pointer, which is worse. The limit: a non-unique filter such as status cannot be solved by
a GSI, and scatter-gather over N shards remains.

**Q6. How does that GSI interact with resharding? (Going deeper)**

This is the trap. Writing the mapping through `read_shard(order_id)` puts it **in the v1
location only** during DUAL_WRITE, so a lookup after cutover — reckoning by v2 — cannot
find it. The fix is to treat the mapping exactly like order data: `write_shards(order_id)`,
writing to both sides while a move is under way. And the resharding pipeline has to
backfill and clean up `order_index` (keyed by order_id) **separately** from `orders`
(keyed by customer_id), because the two tables' moving sets differ. In short: **a secondary
index is another sharded system, and it doubles the cost of resharding.** It is one of the
bigger reasons people reach for Vitess or Citus.

**Q7. Why can two nodes not do automatic failover?**

Because "the other side died" and "the network broke" are **indistinguishable in
principle**. Promote on a wrong guess and there are two primaries — split-brain — and
writes that diverged on both sides cannot be merged: data loss is certain. The answer is a
quorum. With an odd number of three or more, only one side of any partition holds a
majority, so a double promotion is impossible. A **witness** that holds no data and only
votes solves it cheaply as the third member, and it is best placed on a different network
(the cloud) to separate the failure domains. That said, most of the industry does not
implement this itself: it uses a managed service (RDS Multi-AZ) or Orchestrator or
Patroni. With only two nodes, giving up on automation and failing over by hand is the
right answer.

**Q8. Why one circuit breaker per shard, and how does it behave?**

Sharing one means a single shard's failure blocks everything — demolishing the very
isolation that sharding is for. Measured behaviour of independent per-shard breakers: at
the threshold it goes OPEN, and subsequent requests **fail immediately in 7ms** (no
three-second timeout wait, so worker threads stay free and healthy shards keep being
served); after the open period, a half-open trial call restores it automatically. The limit
matters too: being based on a failure count, it cannot catch "slow but successful" (a
freeze) — which is why a latency-based criterion such as Resilience4j's slowCallRate is
needed.

**Q9. When one shard dies, what should the health check say?**

**degraded**, not a whole-service DOWN. A DOWN makes the load balancer pull even the
healthy app instances, **amplifying** a failure affecting a quarter of customers into one
affecting all of them. A partial failure should be reported as partial, and the alerting
should come from observability — per-shard metrics and circuit state.

**Q10. What does a scatter-gather lookup cost, and what is the risk?**

The cost is **linear** in the number of shards: 4 shards, 4 queries; 16 shards, 16
queries. It is the counterpart to the GSI lookup, which is always 2. The risk is
**failure amplification**: a single-shard lookup affects 1/N of customers, while a scatter
fails or goes incomplete in its entirety if just one shard dies. So the policy under
partial failure — fail, or return partial results — has to be decided explicitly; this
implementation returns partial results with a warning log, and says so in the
documentation.

**Q11. Hand-rolled vs middleware (ShardingSphere) vs a distributed database (Citus) — when which?**

Hand-rolled: you understand everything, and you maintain everything. Measured, what was
genuinely valuable was a few dozen lines of algorithm; the other 800 lines were plumbing.
Middleware: it erases that plumbing (routing execution, connections, SQL parsing) through
configuration, but **it does not give you resilience** — circuit breaking and partial
health checks are still yours, and scatter amplifies failures more, not less. A distributed
database: cross-shard joins, 2PC and rebalancing are built in, but you are tied to
Postgres, and **the distribution key design and HA are still human work** (open-source
Citus defaults to RF=1). The deciding question is whether the team can operate repeated
reshardings for five years. Usually the answer is no, so an off-the-shelf tool is right,
and the value of building it yourself is **becoming able to evaluate the tools**.

**Q12. Benchmarking the three approaches — what do you watch out for?**

Six things: applying different load to each (share one seeded workload file across all
three), skipping warm-up (JIT and caches — a discarded segment is mandatory), looking only
at the mean (p99 is what users feel — a distribution with a 19.9ms mean and a 1000ms p99
was reproduced here), measuring once (repeat, and discard when the coefficient of
variation exceeds 20%), resource contention, and cache bias. Above all, **the illusion
that the hand-rolled version is faster**: if joins and aggregates cannot be expressed and
get skipped, the total request count itself is lower — the report has to mark them
(skipped / unsupported) so it is visible that the speed came from not doing the hard
queries.

**Q13. How do schema changes work across N shards?**

To every shard, in the same order, tracked. A `schema_migrations` version table per shard,
idempotent application in filename order, and **drift detection** — fail when versions
disagree between shards. The state where only some shards have the change is the most
dangerous: the same code behaves differently per shard. ALTERing a large table is outside
the tool's scope: apply gh-ost or pt-osc shard by shard. A side lesson: writing the
migration runner's comment filter statement by statement makes the ALTER after a
`-- comment` disappear wholesale — it has to filter line by line. A test caught that for
real.

**Q14. How does backing up a sharded database differ from a single one?**

A globally consistent snapshot is not free in principle. Running
`mysqldump --single-transaction` per shard is consistent only within each shard, and to the
extent the dump times differ, **a cross-shard transaction is backed up by halves**.
Reproduced in simulation here, the mismatches grew in direct proportion to the skew
between shards: at skews of 10, 50 and 200 units, 5, 25 and 100 mismatches.

The answer is what mydumper and XtraBackup do: pause writes briefly (a fence), **run
`START TRANSACTION WITH CONSISTENT SNAPSHOT` on every shard at the same time**, then lift
the fence. Thanks to InnoDB's MVCC the dump keeps seeing the pinned moment, so the
downtime is only the 1-3 seconds up to pinning, and the dump itself may take minutes.

Two things that are easy to miss in the design. (1) The fence needs **a TTL, making it a
lease** — the coordinator dying must not stop the service for good in the course of taking
a backup. (2) The fence alone is not enough; a **quiesce check** is needed — a transaction
that already started may be mid-commit, so `gtid_executed` has to be confirmed stable
twice before the snapshot is pinned, or half a transaction gets captured. The verification
is done with cross-shard invariants: does every order have its GSI mapping, and so on.

**Q15. Kubernetes handles node failure — so why is app-level defence needed?**

Because of the lag. A physical disconnect is instant, but k8s takes about 40 seconds by
default to see the node as NotReady, and Pod eviction comes after that. Requests keep
failing throughout that window. An app-level circuit breaker was measured to open within
seconds and isolate the shard at once. And a database Pod with local storage has no data
if it is moved to another node, so the right answer is to keep it where it is (extend the
tolerations) and solve the problem with replication and promotion. Infrastructure recovery
and application resilience are complements, not substitutes.

**Q16. What if a column's type has to change on a live table? (Say DECIMAL money to BIGINT cents.)**

Expand/Contract. Add the new column (1), dual-write (2), backfill (3), switch reads (4),
and drop the old column after observing long enough (5). The essence is that **each stage
rolls back on its own**: migrating in one jump leaves nothing to revert to, while splitting
it means always having "one step back" available. Stage 4 in particular rolls back
instantly by reverting a setting.

Three easily-missed points were pinned down by tests here. (a) Stage 2 is the most
accident-prone: a failed write to the new column, if it propagates as an exception, breaks
the main operation too, so it is swallowed defensively and only counted. (b) **Authority
follows the read configuration** — after stage 4 it is the other way round, and a failure
on the new column should fail the request, because the side being read must not go quietly
stale. And only by keeping the dual write alive throughout READ_NEW is the old column
current when a rollback comes. (c) The backfill's `WHERE new IS NULL` filter guarantees not
only idempotence but also that a newer dual-written value is not overwritten by a stale
one. Under sharding there is one more: turning on dual writes while only some shards have
the DDL makes every write fail on the others, so all-shards completion is a gate. The
stage-5 drop is the point of no return, so it only runs once "zero reads of the old column"
has been confirmed on a metric — whether it is GitLab-style partitioning and
decomposition, or the resharding here, it ends up being a variation on the same principle.

---

## Introducing this project in an interview (the 30-second version)

"I built the same workload three ways — hand-rolled, ShardingSphere, and Citus. In the
hand-rolled version I built consistent hashing (a measured 19.9% move ratio), the
zero-downtime resharding state machine, a per-shard circuit breaker, and a global
secondary index for reverse lookups by order_id; I found the bug where the GSI collides
with resharding and fixed it with the write-shards double record. My conclusion is that
most teams should use an off-the-shelf tool — but because I built one, I know exactly
where the tools' boundaries are: what they do for you, and what is still your own job."
