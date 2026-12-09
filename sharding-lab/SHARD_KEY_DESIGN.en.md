# Shard key design

This lab reuses the `orders` domain from the first-stage partitioning lab
(`db-partitioning-lab`), so that the difference between *partitioning* (splitting
physically inside one database) and *sharding* (splitting across several independent
database instances) can be felt by hand rather than read about.

## 1. Comparing the candidate shard keys

| Candidate | Upside | Downside |
|---|---|---|
| **customer_id** (chosen) | All of one customer's orders always live on the same shard, so the most common query — "my order list" — only has to look at a single shard (no cross-shard join, no scatter-gather) | VIP customers (those who order a lot) can pile up on one shard: a hotspot |
| order_id | Can be distributed perfectly evenly (if it is a UUID or random) | Fetching "one customer's orders" has to dig through every shard (scatter-gather) |
| region | Good for isolating data per region for operational or compliance reasons (EU data in the EU region only) | Any imbalance in traffic or data volume between regions becomes an imbalance between shards — the same problem as first-stage List partitioning |
| order_date | Makes it easy to move old data wholesale onto a cold-storage shard | Writes pile onto the newest data: the "hot partition" problem, same as first-stage Range partitioning |

**Conclusion: `customer_id` is the primary shard key.** The hotspot problem gets a
mitigation strategy in section 3.

The choice lines up with the partitioning strategies of the first-stage lab:

- Hash partitioning (8 ways on customer_id) — the basic idea of this lab's sharding is
  the same principle, raised to the level of *database instances*.
- The upsides and downsides of Range and List partitioning (hotspots, skewed data)
  reproduce themselves under sharding, and that can be observed here.

## 2. Routing: static modulo vs consistent hashing

| Method | Data moved when resharding (adding or removing a shard) |
|---|---|
| `shard = customer_id % N` (static modulo) | When N changes, **nearly every key changes shard** — a relocation bomb |
| Consistent hashing (+ virtual nodes) | Adding or removing one shard moves **about 1/N of all data** |

The third stage (the resharding simulation) measures that difference as actual rows
moved, so routing from this second stage onwards is **consistent hashing**.

How it is implemented: each physical shard places 150 virtual nodes on a hash ring.
Starting from `hash(customer_id)`, the ring is walked clockwise, and the first virtual
node encountered decides the physical shard. The more virtual nodes, the more evenly
data spreads across shards.

## 3. Mitigating hotspots (one customer's weight) — for reference, practised in stage 3

- **Composite key**: shape the key as `customer_id + order_id % 10` so a single
  customer's orders spread across several sub-shards, accepting in exchange that
  "look up by customer" now queries those shards in parallel (scatter-gather).
- **Detect the hot key and relocate it individually**: keep an exception routing table
  that moves one specific customer_id onto a dedicated shard.
- This lab's code puts a `/api/admin/distribution` endpoint on `ShardAdminController`
  that reports the real data distribution of every shard, so that even distribution —
  or an emerging hotspot — can be watched directly.

## 4. Generating globally unique IDs (avoiding AUTO_INCREMENT collisions)

Because each shard is an independent MySQL instance, a plain `AUTO_INCREMENT` produces
the same id on several shards. The simplest way to solve that without a separate
ID-generation server (Snowflake and the like) is to give each shard a different
**`auto_increment_increment` / `auto_increment_offset`**.

For example, with 4 shards and offsets 1/2/3/4:

- shard0: 1, 5, 9, 13, ...
- shard1: 2, 6, 10, 14, ...
- shard2: 3, 7, 11, 15, ...
- shard3: 4, 8, 12, 16, ...

That yields globally non-overlapping ids with no central coordination.
(Production systems reach for Snowflake or ULID more often, but this scheme is the more
intuitive one for understanding the principle.)
