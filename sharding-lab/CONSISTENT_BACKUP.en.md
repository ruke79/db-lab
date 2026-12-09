# Globally consistent backup

A record of solving the design limit of the old `backup_shards.sh` **by changing the
design**.

---

## Why the old approach cannot work

```bash
for sh in shard0 shard1 shard2 shard3; do
  mysqldump --single-transaction $sh > $sh.sql.gz   # run one after another
done
```

`--single-transaction` gives a consistent snapshot (InnoDB MVCC) **within that shard
only**. But shard0's snapshot is taken at 14:00:00 and shard3's at 14:00:07.

Any cross-shard write that happens in those seven seconds is **backed up by halves**.

```
14:00:01  shard1's dump finishes
14:00:03  an order is created -> written to orders (shard2) and to the order_index mapping (shard1)
14:00:05  shard2's dump finishes
          ↓
The backup holds the order (shard2's dump) but not the mapping (shard1 was already dumped)
```

Restoring that produces "an order that cannot be found by order_id". With a GSI, eventual
consistency can repair it; with a cross-shard transaction such as a bank transfer, the
backup instead immortalises a state where **the money left one account and never arrived
in the other**.

---

## The new design: a fence plus a simultaneously pinned snapshot

This follows exactly what mydumper and Percona XtraBackup do.

**The central insight**: writes do **not** have to be held back until the dump finishes.
Thanks to InnoDB's MVCC, the read view from the moment a transaction began is preserved.
So **as long as a transaction is opened on every shard at the same moment**, writes can
resume straight afterwards and each dump keeps seeing the data as of "the fence".

```
t0  fence ON        - every app instance starts refusing writes
t1  drain           - wait for the writes already in flight to finish
t2  quiesce check   - confirm twice that gtid_executed is stable on every shard
t3  pin the snapshot *  - START TRANSACTION WITH CONSISTENT SNAPSHOT on every shard
                          and record this moment's GTID as the global consistency point
t4  fence OFF       - writes resume (this is where the downtime ends; typically 1-3s)
t5..  the dump runs  - reading the pinned snapshot. New writes are invisible to it.
```

**The downtime is t0 to t4** — writes only; reads continue throughout. The dump itself can
take minutes with no effect on the service.

### Why mysqldump cannot be used

`mysqldump --single-transaction` opens its transaction on its own connection, at a moment
outside our control, so "simultaneously on every shard" is unreachable.

So **the coordinator opens the connections itself, pins the transactions, and dumps with
SELECT over those same connections** — the same thing mydumper does.

---

## Safety device: the fence always expires on its own

The most dangerous failure mode is **the coordinator dying with the fence left standing
forever**, which would mean taking the service down in an attempt to back it up.

So the fence carries a TTL:

- the fence file holds an `expires_at` (30 seconds by default)
- the app checks expiry on every request and **treats an expired fence as absent**
- if the coordinator dies, writes resume automatically within 30 seconds at most
- on the normal path it is released explicitly at t4

In other words, **a fence only stands as long as a live coordinator keeps renewing it** —
the lease pattern.

## Safety device 2: block writes, allow reads

Lookups work normally even while the fence is up. From a user's point of view, saving is
briefly unavailable. Write requests answer **503 with Retry-After**, so clients retry —
backpressure rather than an error.

---

## Why the quiescence check exists

Even behind the fence, **a transaction that already started** may still be in flight. Pin
the snapshot before it commits and half a transaction is captured.

So, immediately before pinning:

1. read `@@global.gtid_executed` on every shard
2. wait a moment and read it again
3. **if the value is unchanged on every shard**, writes really have stopped

If it changed, the drain is still going, so retry (up to N times). Without this check, the
snapshot can be pinned in a state where "the fence is up but nothing actually stopped".

---

## Restore and verification

`restore_consistent.py` checks the manifest's global consistency point and restores every
shard together.

After restoring, **cross-shard invariants** are actually checked
(`verify_consistency.py`):

- does every `orders` row have its matching `order_index` mapping (nothing dangling)
- does every `order_index` mapping point at an order that exists (no orphan mappings)
- does the mapping's customer_id match the order's actual customer_id

Backed up the old way, this check **fails** — which was the problem. Backed up the new
way, it has to pass. That is the acceptance criterion for this change of design.

---

## The two modes

| Mode | Downtime | Correctness | When |
|---|---|---|---|
| `snapshot` (default) | 1-3s, only up to pinning the snapshot | Globally consistent | Normally |
| `fence-full` | The whole duration of the dump | Globally consistent | Small data, or when MVCC cannot be trusted |
| (the old `backup_shards.sh`) | 0s | **Within a shard only** | Kept for reference |

---

## The limits that remain (honestly)

- **Reads are not blocked**: a read during the fence may see data from after the snapshot.
  That does not affect the backup's consistency, but "what the backup holds" and "what the
  user saw on screen" can differ.
- **The app has to honour the fence**: a client that knows nothing about it — a batch job
  connecting straight to the database — defeats it. Production needs either a
  database-level `FLUSH TABLES WITH READ LOCK` alongside, or every write path forced
  through the app.
- **An MVCC transaction stays open a long time**: a long dump piles up undo log and eats
  disk. At volume, a physical backup like XtraBackup is the standard answer.
- **This implementation is a logical backup (SELECT-based), so it is slow**: unsuitable at
  hundreds of GB. It is for proving the concept and for small to medium data.

---

## Verification (actually run)

### The fence's safety properties (run and confirmed in both Python and Node)

| Check | Result |
|---|---|
| Writes are blocked while the fence is held | PASS |
| An explicit release lets writes through at once | PASS |
| **The coordinator dies, and writes pass again once the TTL expires** | **PASS** (no permanent outage) |
| An expired fence is distinguished as `staleFencePresent` | PASS |
| An atomic write (rename) prevents a partial read | PASS |
| A corrupt JSON file leaves the current state in place | PASS |
| **Node interprets a file written by Python identically** (seconds to milliseconds) | **PASS** |

### The effect of the design change (quantified in simulation)

After generating 2,000 cross-shard writes (the order on shard A, its GSI mapping on shard
B), both backup approaches were checked against the cross-shard invariants.

| Approach | Skew between shards | Mismatches |
|---|---|---|
| Sequential backup (the old one) | 10 units | **5** orders with no mapping |
| Sequential backup (the old one) | 50 units | **25** orders with no mapping |
| Sequential backup (the old one) | 200 units | **100** orders with no mapping |
| **Fenced backup (the new one)** | 0 (pinned simultaneously) | **0 — I1, I2 and I3 all PASS** |

The mismatches are directly proportional to the skew, which means the slower the dump —
the larger the data — the more it breaks.

### The test suite

`tests/python/test_backup_consistency.py` (5 tests):

- a sequential backup **must** violate the invariants (reproducing the problem)
- a fenced backup **must** satisfy all of them (confirming the fix)
- skipping the quiesce check captures half a transaction (demonstrating why quiescence is
  needed)
- orphan mappings and customer_id mismatches are detected

Overall: `./run_tests.sh` gives 42 Python tests and 11 Node tests passing.

## Not verified (stated honestly)

- **The central SQL assumptions are verified against a real MySQL 8.0** (with GTID
  enabled):
  1. while writes are in flight, a change in `gtid_executed` is detected — the quiesce
     check can recognise that it needs to retry
  2. once writes stop, the GTID is stable — the condition for the quiesce check to pass
     holds
  3. after `START TRANSACTION WITH CONSISTENT SNAPSHOT`, an INSERT from outside is
     invisible within the snapshot (measured: 20014 inside vs 20015 outside) — the MVCC
     premise the post-fence dump rests on
- **Verified across multiple instances**: with two independent mysqld instances (separate
  datadir, port, server_uuid and GTID) holding orders and GSI mappings crosswise, the two
  approaches were measured against each other. The sequential backup, through the
  difference in dump times, gave **50 orders against 51 mappings — an orphan mapping, a
  violation of I2** — while the simultaneous CONSISTENT SNAPSHOT matched at **51/51** even
  with a deliberate gap between the dumps, and the pair written after the fence lifted
  (number 52) was excluded from both sides exactly.
  To reproduce: `sudo scripts/setup_multi_instance_mysql.sh` (N instances; no second
  physical machine needed).

### The whole pipeline, measured (4 mysqld instances, 20,000 rows each, plus 80,030 GSI mappings)

`backup_consistent.py` was run against four genuinely independent instances
(:13307-13310, each with its own server_uuid and GTID). With crosswise writes landing
orders and GSI mappings on **different instances** at dozens per second, the two
approaches were compared under the same conditions:

| Approach | Orders / mappings | I1 mapping exists | I2 orphan mappings | I3 values agree |
|---|---|---|---|---|
| Sequential backup (a separate snapshot per shard, 0.8s apart) | 80,170 / 80,167 | **FAIL** (6) | **FAIL** (3) | PASS |
| **Fenced backup** (pinned simultaneously) | **80,187 / 80,187** | **PASS** | **PASS** | **PASS** |

**Measured write downtime: 1.41 seconds** (stable at 1.409-1.411s across repeated runs) —
the "1 to 3 seconds" the design document claimed, confirmed by measurement. The dump
itself (80,000-160,000 rows) takes another 3-4 seconds afterwards, with no effect on the
service.

**The quiesce check was confirmed to work, by accident**: in the first test a worker
INSERTed straight into the database without going through the app, and the quiesce check
retried five times and then **aborted** the backup with a `RuntimeError`
(`writes still in flight: ['shard0']`). That is the design working as intended — when a
client ignores the fence, it fails rather than producing a quietly broken backup. It was
the moment the "the app has to honour the fence" line under "the limits that remain"
turned into a measurement.

To reproduce: `bash scripts/setup_multi_instance_mysql.sh 4`, leave `config/shards.yml`
alone since 127.0.0.1:13307-13310 is already its default, then
`SHARD_PASSWORD= python3 scripts/backup_consistent.py`
(a multi-instance mysqld has an empty root password; the port convention is in
../PORTS.en.md).

- **Still unverified**: behaviour with a network between physical servers — a quiesce check
  and a simultaneous pin with latency in between — and the dump time at volume (hundreds
  of millions of rows). On a first run in a real environment, check:
  1. that `SELECT @@global.gtid_executed` returns a value (GTID mode must be on)
  2. that the quiesce check passes (if it does not, some client is ignoring the fence)
  3. that the downtime falls in the expected range of 1-3 seconds
- **The Spring app's fence behaviour**: the code is ported, but its JUnit tests are unrun
  in this environment and the behaviour against a real MySQL is unverified. If the Spring
  app ignores the fence, the quiesce check fails and the backup is **aborted** — a safer
  failure than a quietly broken backup.
