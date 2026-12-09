# Shard Key Design Playbook

[日本語](SHARD_KEY_PLAYBOOK.md) | [English](SHARD_KEY_PLAYBOOK.en.md)

A decision guide you can apply to a new project, grounded in what large services
(Figma, Notion, Instagram) have published about their own migrations.

---

## Stage 0: Do you actually need sharding? (most projects stop here)

**Sharding is a last resort.** It comes after you have exhausted, in order:

1. **Index and query tuning** — most of "the database is slow" is solved here
2. **Vertical scaling** — in 2020 Figma was running on a single largest-available RDS instance
3. **Caching and read replicas** — a read-heavy workload goes a long way on these alone
4. **Vertical partitioning** — move groups of tables to separate databases.
   Figma bought itself considerable time this way and called it "a stepping stone to horizontal sharding"
5. **Horizontal sharding** ← only now

### The signal that you should shard (Notion's case)

What pushed Notion to shard was not slowness. **Postgres VACUUM started failing to keep up**,
and left unchecked that leads to TXID wraparound — transaction ID exhaustion that stops the whole
database. In other words, the real signal is not *performance* but *an operational ceiling*.

Checklist:

- [ ] Is there vertical headroom left on a single instance? (if yes, it is not time)
- [ ] Are **maintenance jobs** — VACUUM, backup, schema change — **failing to finish in their window**?
- [ ] Is the ceiling on write IOPS? (if it is reads, replicas solve it)
- [ ] Can vertical scaling not absorb the next 12-18 months of growth?

If all four are not "yes", deferring is the right call. Sharding permanently adds maintenance
burden, application constraints, and architectural lock-in.

---

## Stage 1: Find candidates — look for the entity boundary

A good shard key is almost always a **natural ownership boundary**: the fence around data as
your users perceive it.

| Service | Shard key | Why |
|---|---|---|
| Notion | `workspace_id` | users work inside one workspace |
| Instagram | user / media ID | feeds are read per user |
| This lab | `customer_id` | orders are read per customer |
| B2B SaaS in general | `tenant_id` / `org_id` | tenant data never mixes |

**The central question**: "In this service, what is the unit across which data never mixes?"

That is your shard key. In B2B it is nearly always the tenant or organization ID.

### Figma's counter-example: you do not have to pick just one

Figma uses **a different key per group of tables** — user ID for one group, file ID for another,
organization ID for a third. They call such a group a **colo**.

The rule: **joins are allowed only within a colo, and only on the shard key.**

This matters because dropping the belief that every table must share one key makes the design far
more natural. The order domain can shard on `customer_id`, the product catalogue can stay unsharded
as a reference table, and logs can be split by time.

---

## Stage 2: Score the candidates against real traffic (the core)

**Measure, do not guess.** Figma built a framework to predict how real production traffic would
behave under each candidate shard key — they called it *shadow readiness*.

`scripts/analyze_shard_key.py` in this repository does the same job:

```bash
python3 scripts/analyze_shard_key.py \
  --log samples/ecommerce_workload.jsonl \
  --keys customer_id,order_id,seller_id,region --shards 8
```

The input is a real query log, extracted from slow query logs, APM traces, or application logs.

### Four metrics

| Metric | Meaning | Target |
|---|---|---|
| **Single-shard rate** | what share of queries finish on one shard | **90% or above** |
| Data skew | largest shard / average (by volume) | 1.3x or below |
| Load skew | largest shard / average (by requests) | 1.3x or below |
| Distinct keys | cardinality | at least shard count x 100 |

### Measured example (the sample in this repository: 20,000 queries, 8 shards)

```
candidate           single-shard%   data skew   load skew   distinct
customer_id                 85.0%       1.03x       1.11x     12,676   <- recommended
order_id                    10.1%       1.07x       1.08x      2,022   x  disqualified
seller_id                   27.5%       1.07x       3.02x      2,123   x  disqualified
region                      82.8%       4.00x       3.98x          4   x  disqualified
```

**Three traps** surface here at once.

**Trap 1 — an even distribution does not make a good key.**
`order_id` is perfect on both data and load skew at 1.07x, yet only 10% of queries land on a
single shard, because queries do not filter on `order_id` (they filter on `customer_id`).
**Matching the access pattern matters far more than an even spread.**

**Trap 2 — even data can hide uneven load.**
`seller_id` has 1.07x data skew but 3.02x load skew, because a single large seller accounts for
30% of traffic. **Row distribution and QPS distribution are different metrics.**

**Trap 3 — never pick a winner on one metric.**
`region` has the second-highest single-shard rate at 82.8%, but with only 4 distinct values it
cannot even be spread over 8 shards. That is why the tool disqualifies it.

---

## Stage 3: Check immutability and the future

Good numbers can still lose here.

### Is the key immutable?

When a shard key changes, that row has to **move to a different shard** — effectively a miniature
resharding.

- Good: `customer_id`, `tenant_id`, `created_at` (never change)
- Bad: `status`, `category`, `assigned_team` (change often)
- Worst: `email` (an identifier the user can change)

Never shard on a value that can change.

### Will it survive future access patterns?

90% today can be broken by a feature shipped in six months.

Questions to ask:

- What if admin screens and analytics grow? (they are usually cross-shard)
- What if search is added? → Instagram moved search into a separate system (Elasticsearch, then
  Unicorn). **Do not try to solve everything inside the sharded database.**
- What if B2B customers ask for reports spanning several tenants?

### How will you absorb the cross-shard queries?

The list of cross-shard queries the tool prints *is* your design backlog. The options:

| Situation | Approach |
|---|---|
| Reverse lookup on a unique key (order_id → order) | **GSI** (implemented in this lab) |
| Filtered search (status, tags, full text) | **A separate search system** (Elasticsearch, etc.) |
| Admin aggregation and reporting | **An analytics replica** (ETL into Snowflake / BigQuery — Notion's approach) |
| Joining a small reference dataset | **Replicate the reference table** (Citus reference tables) |
| Scatter you genuinely cannot avoid | Allow it, but **measure the ratio** and cap it |

---

## Stage 4: Logical sharding first, physical sharding second (Figma's key technique)

This cuts risk dramatically, so it gets its own stage.

Figma split the migration in two:

1. **Logical sharding** — queries still go to **a single database**, but they are routed as if it
   were sharded. They implemented it with Postgres views:
   `CREATE VIEW table_shard1 AS SELECT * FROM table
   WHERE hash(shard_key) >= min AND hash(shard_key) < max`
2. **Physical sharding** — only then is the data actually copied to new servers

Why this is good: **stage 1 surfaces every application compatibility problem.** The data is still
in one place so you can roll back at any time, and you find issues like "this query arrives without
a shard key" without moving a byte.

Applied to a new project: **you may start with one shard, but put the routing layer in from day
one.** Then adding shards later does not mean changing the application.

---

## Stage 5: Create more logical shards than physical ones

A technique Instagram and Notion both used.

- Instagram: thousands of **logical shards** mapped onto far fewer physical servers
- Notion: 2021 was 32 hosts x 15 logical shards = 480; 2023 was 96 hosts x 5 logical shards = **still 480**

The point is to **fix the number of logical shards** and grow only the physical servers. Scaling
then becomes "move a logical shard to another server" rather than "redistribute the data", which is
far simpler.

That is how Notion scaled in 2023 while leaving all 480 logical shards untouched and taking
physical instances from 32 to 96.

**Recommended**: pick 10-50x your expected maximum physical shard count (for example 512 or 1024).
A power of two makes splitting easy.

---

## Stage 6: Record the decision (ADR)

Write the decision down, for yourself in six months and for whoever follows you.

```markdown
# ADR-001: Adopt customer_id as the shard key

## Context
- The orders table holds 800M rows and write IOPS has hit its ceiling. VACUUM no longer finishes within 24h.
- Candidates: customer_id / order_id / seller_id / region

## Measurement (20,000 real queries, assuming 8 shards)
- customer_id: single-shard 85%, data skew 1.03x, load skew 1.11x
- order_id:    single-shard 10%   <- rejected: access pattern mismatch
- seller_id:   load skew 3.02x    <- rejected: large-seller hotspot
- region:      4 distinct keys    <- rejected: insufficient cardinality

## Decision
Adopt customer_id. 512 logical shards, 4 physical shards initially.

## Cross-shard queries to absorb
- seller_dashboard (8.0%): denormalise a per-seller read model into separate storage
- search_by_status (5.1%): move to Elasticsearch
- single order lookup by order_id: build a GSI

## What cannot be undone
- customer_id must stay immutable. If a customer-merge feature appears, revisit this.
```

---

## Summary checklist

For a new project, work through it in this order:

- [ ] 0. Confirm there is genuinely no alternative (vertical scaling / cache / vertical partitioning)
- [ ] 1. Derive 3-4 candidate keys from natural ownership boundaries
- [ ] 2. **Measure against a real query log** (`analyze_shard_key.py`) — target 90% single-shard
- [ ] 3. Check data skew and **load skew separately** (hotspots)
- [ ] 4. Confirm the key is immutable and survives future patterns
- [ ] 5. Decide how each cross-shard query will be absorbed (GSI / search engine / analytics DB)
- [ ] 6. More logical shards than physical ones (512, say), routing layer from the very first shard
- [ ] 7. Logical sharding → verify → physical sharding, in that order
- [ ] 8. Record the decision and its measured basis in an ADR

---

## Sources

- **Figma** — nine months of horizontal Postgres sharding: colos (a different key per table group),
  DBProxy (query parsing → logical shard → physical shard), view-based logical sharding, and the
  shadow readiness framework
- **Notion** — sharding on `workspace_id`, 480 logical shards held constant, verified with
  dual writes and dark reads
- **Instagram** — thousands of logical shards onto few physical servers, with search split out
  into a separate system
