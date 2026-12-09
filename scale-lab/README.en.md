# Scale, hardware failure and tuning lab

[日本語](README.md) | [English](README.en.md)

Measurement tools of a **different lineage** from the correctness tests
(sharding-lab/run_tests.sh). There is no pass or fail here, the results depend on the
hardware, and the numbers are only ever used as "a relative comparison on this machine".

## Layout

Every script picks its target with `--db mysql|pg` (mysql by default). Connections,
containers and ports for each engine live in one place, `scripts/scalelab_db.py`.

```
scale-lab/scripts/
├── generate_scale_data.py   # bulk load (pipelined, can grow an existing table further)
├── measure_at_scale.py      # how long operational work takes at scale + the write stall during ALTER
├── compare_scales.py        # the growth curve across scales (constant / linear / superlinear)
├── inject_hw_failure.sh     # hardware fault injection (several safety interlocks)
├── hw_probe.py              # records writes during a fault, once a second, through a circuit breaker
├── tuning_ab.py             # A/B of server parameters (keeps measurement hygiene)
└── scalelab_db.py           # the shared MySQL / PG connection layer
docker-compose.yml           # for measurement: scalelab-mysql(:13320) / scalelab-pg(:15420)
                             # for fault injection: scalelab-hw-mysql(:13321) / scalelab-hw-pg(:15421) — profile hw
```

> The README before 2026-12-09 introduced the scripts above, but only `tuning_ab.py` was
> actually in the repository. The rest were written on that day.

## Scale (generate / measure / compare)

```bash
docker compose up -d scalelab-mysql
python3 scripts/generate_scale_data.py --rows 10000000      # 10 million
python3 scripts/measure_at_scale.py --include-alter --include-backup
python3 scripts/generate_scale_data.py --rows 100000000     # grow the same table to 100 million
python3 scripts/measure_at_scale.py --include-alter --include-backup
python3 scripts/compare_scales.py
```

`measure_at_scale.py` times COUNT, a primary-key lookup, four kinds of ALTER and mysqldump,
and while the ALTER runs it keeps INSERTing from a separate connection to record
**the longest a single write was blocked**. `compare_scales.py` takes the growth exponent
between two scales, k = log(t2/t1)/log(n2/n1), and calls it constant, sublinear, linear or
superlinear. Results land in `results/scale-<rows>-<timestamp>.json`.

### Measured (2026-12-09, test machine: 24 cores / 125GB RAM / NVMe, MySQL 8.0.46, 8GiB buffer pool)

The same `orders_big` table was grown from 10 million to 100 million rows and measured twice.
Each ALTER was measured once per scale.

| Operation | 10M rows | 100M rows | Exponent k | Verdict | Longest write stall during ALTER (10M → 100M) |
|---|---|---|---|---|---|
| Table size | 1.04 GiB | 10.43 GiB | 1.00 | linear | |
| Primary-key lookup | 0.24 ms | 0.42 ms | 0.24 | constant | |
| `COUNT(*)` | 0.12 s | 3.92 s | 1.53 | superlinear | |
| ADD COLUMN `INSTANT` | 0.57 s | 2.52 s | — | (see the note below) | 0.53 s → 2.52 s |
| ADD INDEX `INPLACE, LOCK=NONE` | 36.9 s | 355 s (5.9 min) | 0.98 | linear | 5 ms → 39 ms |
| Table rebuild `INPLACE, LOCK=NONE` | 180 s | 1,114 s (18.6 min) | 0.79 | sublinear | 33 ms → 145 ms |
| Table rebuild `COPY` | 23.8 s | 671 s (11.2 min) | 1.45 | superlinear | **23.7 s → 671 s** |
| mysqldump (logical backup) | 8.0 s | 82 s | 1.01 | linear | |

Loading: 552 seconds to add 90 million rows (163k rows/s). Up to 10 million rows it ran at
315k rows/s — it slowed down as the table grew past the buffer pool.

How to read it

- **`COPY` is fast, but every write stops while it runs.** At 100 million rows a single INSERT
  waited 671 seconds — eleven minutes with no writes served. `INPLACE, LOCK=NONE` takes
  1.7 times longer, but a write waited at most 0.145 seconds. This is why, for a schema change
  on a large table, "can writes still go through" comes before "how long will it take"
  (and why gh-ost and pt-osc exist).
- **Superlinear growth appears at the buffer-pool boundary.** 10 million rows (1GiB) fit in the
  8GiB buffer pool; 100 million (10.4GiB) do not. `COUNT(*)` and `COPY` took 34× and 28× for
  10× the data not because of their algorithms but because the work moved from memory to disk.
  This is the point where "ten times the data, ten times the time" stops holding.
- **INSTANT ADD COLUMN is itself constant.** Measured again on the same 100 million rows right
  afterwards it takes 0.07 seconds (including the docker exec overhead), repeatably. The
  0.57s / 2.52s in the table above only appeared on the first run, and writes were blocked
  alongside it (a metadata lock). The cause was not established — the best guess is the
  aftermath of the bulk load just before it. That is why no exponent is given.
- These are single measurements, so expect error of tens of percent. Only the trend is used:
  constant / linear / superlinear, and whether writes stop.

### PostgreSQL, measured (2026-12-09, PostgreSQL 16.15, shared_buffers 8GiB, maintenance_work_mem 1GiB)

The same data from the same seed. During each ALTER, **writes and reads** were each sent
continuously from their own connection.

| Operation | 10M rows | 100M rows | Exponent k | Longest write / read stall at 100M |
|---|---|---|---|---|
| Table size | 1.44 GiB | 16.28 GiB | 1.05 | |
| Primary-key lookup | 0.12 ms | 0.20 ms | 0.21 constant | |
| `COUNT(*)` | 0.22 s | 3.34 s | 1.17 linear | |
| ADD COLUMN (NULL) | 0.00 s | 0.00 s | constant | 1 ms / 1 ms |
| `CREATE INDEX CONCURRENTLY` | 3.7 s | 44.6 s | 1.08 linear | **1 ms / 3 ms** |
| `CREATE INDEX` | 2.3 s | 22.6 s | 0.99 linear | **22.5 s** / 1 ms |
| `ALTER COLUMN TYPE` int↔bigint (rewrite) | 9.0 s | 83.3 s | 0.97 linear | **82.9 s / 82.9 s** |
| `VACUUM FULL` (rewrite) | 7.7 s | 95.3 s | 1.09 linear | **95.3 s / 95.3 s** |
| pg_dump | 5.7 s | 57.9 s | 1.01 linear | |

Loading: 225 seconds to COPY 90 million rows (400k rows/s) — 2.5 times MySQL's LOAD DATA
(163k rows/s).

What to read against MySQL

- **The locks reach differently.** A PG table rewrite (`ALTER COLUMN TYPE`, `VACUUM FULL`) takes
  ACCESS EXCLUSIVE, so it blocks **reads as well** — at 100 million rows SELECT stopped for
  83 to 95 seconds. MySQL's `COPY` rebuild blocks writes but lets reads through. Conversely, PG
  has no built-in online rewrite like MySQL's `INPLACE, LOCK=NONE` (that is pg_repack territory).
- **Adding an index needs `CONCURRENTLY`.** A plain `CREATE INDEX` is twice as fast, but every
  write is blocked while it runs (22.5 seconds). With `CONCURRENTLY` a write waited 1ms.
- **PG looks much faster, but the conditions are not equal.** A rewrite took 83–95 seconds
  against MySQL's 671 seconds for COPY; an index 45 seconds against 355. Candidate causes:
  ① PG's `maintenance_work_mem` of 1GiB plus parallel index build, against InnoDB's
  `innodb_sort_buffer_size` default of 1MiB;
  ② PG also uses the OS page cache (this machine has 125GB of RAM), so the 16GiB table was
  effectively in memory, while MySQL on `O_DIRECT` had only its 8GiB buffer pool. That is why
  the "superlinear past the buffer pool" that MySQL showed did not appear on PG
  (`COUNT(*)` at k=1.17).
  Read this as **a difference of configuration and memory boundaries**, not of engine quality.

## Hardware failure (inject_hw_failure.sh + hw_probe.py)

A device-mapper target is layered over a dedicated loop disk, and the MySQL data directory sits
on top of that. Swapping only the dm table applies `dm-delay` (slow), `dm-flakey`
(intermittent failure) or `dm-error` (everything fails). A real kernel crash via sysrq is also
possible, behind its own interlock. Four interlocks: only a dedicated loop device / a marker
check / a typed confirmation / crash additionally needs an environment variable.

```bash
sudo scripts/inject_hw_failure.sh setup                       # a 4GB loop disk
docker compose --profile hw up -d scalelab-hw-mysql
python3 scripts/hw_probe.py --duration 150                     # terminal 1
sudo scripts/inject_hw_failure.sh scenario                     # terminal 2
sudo scripts/inject_hw_failure.sh teardown                     # clean up
```

`scenario` walks through a 20-second baseline → disk-slow 100ms for 30 seconds → restore for
20 seconds → disk-flaky 5/2 for 30 seconds → restore, and records each transition time in
`/var/tmp/scale-lab-hw/events.log`. `hw_probe.py` sends its writes through sharding-lab's real
circuit breaker and writes, once a second, the counts of success / slow success / failure /
rejection along with the latency and the breaker's state to `results/hw-probe-<timestamp>.csv`.

### Measured (2026-12-09, `scenario` + `hw_probe.py`, a write = one autocommit INSERT, breaker: 5 consecutive failures → OPEN for 5s)

| Phase | Writes/s | Latency (p50) | Failures | Breaker |
|---|---|---|---|---|
| Normal | 38–39 | 5.9 ms | 0 | CLOSED |
| disk-slow 100ms | **2** | **520–780 ms** (about 100×) | **0** | **stayed CLOSED** |
| disk-flaky 5s/2s, first down | 0 | — | connection refused | OPEN within a second |
| afterwards (including after restore) | 0 | — | connection refused | OPEN ↔ failing trial call, repeatedly (opened 26 times) |

What this established

1. **A slow success will not open the breaker.** During disk-slow every write "succeeded", but
   throughput went from 39 to 2 per second (down 95%) and a single write took 0.5–0.8 seconds.
   With zero failures, a failure-count breaker stayed CLOSED the whole way. From the caller's
   side this is an outage; from the breaker's side it is normal. This is why a latency-based
   verdict is needed (something like Resilience4j's slowCallRate).
2. **Intermittent I/O failure does not stay intermittent.** In the first down window InnoDB
   **killed itself** with `fsync() returned EIO, aborting` — writing on after a failed fsync can
   corrupt data silently, so it aborts deliberately. A refused connection fails immediately, so
   the breaker went OPEN within a second (fail fast worked as intended).
3. **Repairing the disk does not bring the database back.** ext4 flipped to `emergency_ro`
   (read-only) on a failed journal write, so even after the restore mysqld failed to start with
   `ibdata1 must be writable` and went into a restart loop. Even once the hardware is back, a
   **step that needs a human** remains: remounting the filesystem (fsck). The breaker only sent
   a trial call every 5 seconds, failed and opened again — a breaker contains a fault, it does
   not fix it.

### MySQL and PostgreSQL measured together (2026-12-09 09:52, both engines on the same loop disk, one scenario run)

| Phase | MySQL 8.0 (O_DIRECT, fsync per commit) | PostgreSQL 16 (synchronous_commit=on) |
|---|---|---|
| Normal | 39/s, 5.5 ms | 44/s, 3.0 ms |
| disk-slow 100ms | **2/s, 510–830 ms**, 0 failures, breaker CLOSED | **4–5/s, 205–250 ms**, 0 failures, breaker CLOSED |
| disk-flaky, first down (00:53:20.34) | `fsync() returned EIO, aborting` | `PANIC: could not fdatasync file "000000010000000000000001"` |
| immediately after | container restart → `ibdata1 must be writable`, repeatedly | postmaster attempts crash recovery at once, **without a container restart** → `could not fsync ... Input/output error` → fails → restarts, repeatedly |
| after restore | did not recover (ext4 `emergency_ro`) | did not recover (same reason) |

- **Both engines killed themselves inside the same hundredth of a second.** Writing on after a
  failed fsync means the page cache and the disk diverge while "success" keeps being returned
  (the 2018 PostgreSQL fsyncgate). So both choose to die rather than continue — PG with a
  PANIC, InnoDB with an abort.
- **On a slow disk PG degraded half as much.** Per commit, PG does one WAL fdatasync; InnoDB
  does its redo write and fsync plus the O_DIRECT path. On a disk that adds latency, the number
  of synchronous I/Os per commit is the latency multiplier. Either way there were no failures,
  so the breaker stayed CLOSED throughout.
- **PG tries to come back inside its own process first** (`restart_after_crash=on`, "all server
  processes terminated; reinitializing"). Had the disk only wobbled briefly, that structure
  would have returned faster than MySQL's. This time the filesystem itself went read-only, so
  both needed a human.

> To run it again, start from `teardown` → `setup`, because the filesystem may have gone
> read-only.
> (If `findmnt -o OPTIONS /var/tmp/scale-lab-hw/mnt` shows `emergency_ro`, that is the state.)
> Result files: `results/hw-probe-*.csv` (per second) and `/var/tmp/scale-lab-hw/events.log`
> (transition times).
> In this run the probe and the scenario started out of step, so only the first 20 of the
> 30 disk-slow seconds were recorded.

## A/B of server parameters (tuning_ab.py)

**Tuning queries, indexes and execution plans belongs to a separate project.** What is covered
here is only the **durability ↔ throughput trade-off of server parameters**, which meshes
directly with this lab.

Measurement hygiene: one variable at a time / discard one warm-up run / take the median of the
repeats / discard any result whose coefficient of variation exceeds 20% / restore the original
value when finished.

```bash
python3 scripts/tuning_ab.py --var innodb_flush_log_at_trx_commit --values 1,2,0
python3 scripts/tuning_ab.py --var sync_binlog --values 1,0
python3 scripts/tuning_ab.py --db pg --var synchronous_commit --values on,off
```

The target is the measurement container (scalelab-mysql / scalelab-pg). On PG, variables that
can be changed per session (`synchronous_commit`, `commit_delay` and the like) are set with a
session `SET`; variables that need a reload go through `ALTER SYSTEM` + `pg_reload_conf()` and
are put back with `ALTER SYSTEM RESET` at the end.

### Measured (2026-12-09, this machine's NVMe, 1,000 autocommit INSERTs × one warm-up + 3 runs, every CV at or under 5%)

| Engine | Setting | rows/s | Relative | Durability |
|---|---|---|---|---|
| MySQL 8.0 (O_DIRECT) | `innodb_flush_log_at_trx_commit=1` | 200 | 1.00× | fsync per commit, nothing lost |
| | `=2` | 6,870 | 34× | about a second's worth lost on an OS crash |
| | `=0` | 8,526 | 43× | about a second's worth lost on an mysqld crash alone |
| PostgreSQL 16 | `synchronous_commit=on` | 474 | 1.00× | WAL fsync per commit, nothing lost |
| | `=off` | 8,365 | 18× | recent commits can be lost on a crash, but nothing is corrupted |

- For the same "fsync on every commit", PG (474) is 2.4 times faster than MySQL (200). On top of
  the per-commit redo log fsync, MySQL also goes through O_DIRECT and the doublewrite path.
  This is only a relative figure for this machine.
- The multiplier from loosening the setting (34× / 18×) is far larger than in the older
  measurement below (1.4×). That one ran where fsync was cheap (a container's default storage);
  on this machine's NVMe a single fsync is expensive. **"How many times faster if you loosen it"
  is 1.4× or 34× depending on the storage** — which is exactly why the absolute numbers must not
  be carried elsewhere.
- PG can choose `synchronous_commit` per transaction, so only log-like data need be off.
  MySQL's `innodb_flush_log_at_trx_commit` is server-wide.

An older measurement, for contrast (2026-08, a different container environment, 800 autocommit
INSERTs × 3 runs):

| innodb_flush_log_at_trx_commit | rows/s (median) | Relative | Durability |
|---|---|---|---|
| 1 (fsync per commit) | 1,603 | 1.00× | nothing lost — required for anything payment-like |
| 2 (fsync once a second) | 2,248 | 1.40× | about a second's worth lost on an OS crash |
| 0 (loose) | 2,475 | 1.54× | the most dangerous |

These numbers are the reason for temporarily lowering the setting to 2 during a bulk load and
restoring it afterwards. The absolute values depend on the machine, so they are only ever used
as a relative comparison.

## Verification level

**Run and verified (2026-12-09)**: the actual load of 10 million and 100 million rows and the
measurement of ALTER / COUNT / dump, the compare verdicts, fault injection with dm-delay
(disk-slow) and dm-flakey (disk-flaky) and the observation of the breaker, and
**the measurement of the three flush-policy values with tuning_ab (the table above)**.
**Run and verified (PostgreSQL, 2026-12-09)**: the load, ALTER and dump at 10 million and
100 million rows, the synchronous_commit A/B, disk-slow and disk-flaky.
**Not verified**: disk-error on its own; fill (ENOSPC) — not run with the new scripts;
the sysrq crash (deliberately not done).
