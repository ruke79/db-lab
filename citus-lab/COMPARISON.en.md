# Citus - what a distributed database does for you

[日本語](COMPARISON.md) | [English](COMPARISON.en.md)

Citus is unlike the other labs in this repository. In the hand-rolled implementation
([`../sharding-lab/`](../sharding-lab/README.en.md)), **the application does the
routing**. With Citus, **the database itself is distributed**. The application just
throws SQL at Postgres.

The point of this lab is not "how to use Citus". It is to see **how a distributed
database makes ordinary the things the hand-rolled implementation could not even express**
- cross-shard joins, distributed transactions - and to understand what that costs.

---

## The fundamental difference between the three approaches

| | Hand-rolled (sharding-lab) | Middleware (ShardingSphere et al.) | Citus |
|---|---|---|---|
| Who routes | Application code | JDBC middleware | **The database** |
| Does the app know about sharding | Completely | A little | **Not at all** |
| Cross-shard joins | Impossible | Limited | **Native** |
| Distributed transactions | None (imitated with a repair log) | Needs XA on top | **Built in (2PC)** |
| Resharding | Implement the state machine yourself | A data pipeline | **One function** |
| Which database | Any | MySQL / PG / others | **Postgres only** |

The point: **the higher the level of abstraction, the simpler the application - and the
less freedom and portability you keep.**

> The middle column's implementation (ShardingSphere) is not in this repository. It exists
> in the local labs; here it is included as a reference point for the comparison.

---

## Citus's three table types (the whole of the design)

### 1. Distributed table

```sql
SELECT create_distributed_table('orders', 'customer_id');
```

Splits the table by `customer_id` into 32 shards (the default) and spreads them across the
workers. Same principle as the hand-rolled "look up the shard from customer_id", except
the database does it.

### 2. co-location - the key to avoiding cross-shard joins

```sql
SELECT create_distributed_table('orders', 'customer_id', colocate_with => 'customers');
```

**The same customer_id always lands on the same shard of the same worker.** One
customer's rows in customers, orders and order_items end up physically on one worker. So
a join "within one customer" never crosses the network; it finishes locally on that worker.

This is the mechanism by which Citus does what the hand-rolled implementation **could not
even express**. That implementation sharded only orders, so an orders-customers join was
not possible at all.

### 3. Reference table

```sql
SELECT create_reference_table('products');
```

Replicates a small, frequently joined table **in full to every worker**. order_items
(distributed) JOIN products (reference) then finishes locally on each worker, in parallel.

The idea is the same as setting up a read replica by hand. Citus offers it as a table type.

---

## What you check for yourself (the scripts)

```bash
docker compose up -d
./scripts/01-register-workers.sh    # register the three workers
./scripts/02-setup-tables.sh        # distributed / reference tables + data
./scripts/03-query-demos.sh         # EXPLAIN on the cross-shard queries
./scripts/04-failure-demo.sh        # a worker goes down
./scripts/05-rebalance-demo.sh      # rebalancing
./scripts/verify.sh                 # asserts the observations above as PASS / FAIL
```

In the EXPLAIN output of `03`, it should read:

- four-way join for a single customer → `Task Count: 1` (one worker does all of it - that
  is co-location working)
- the global aggregate → `Task Count: 32` (every shard, in parallel)

"Should" because, as the README's "How far this is verified" says, the cluster has not been
started and checked yet. `verify.sh` is what settles it.

---

## What Citus does not give you for free (the honest limits)

### Pick the distribution key wrong and it is just as slow

The benefit of co-location only appears **when the joins and filters use the distribution
key**. Shard by `customer_id` and then join often on `product_id`, and you cross shards
every time. Designing the distribution key is still a human job - the same problem worked
through in [`../design-lab/SHARD_KEY_PLAYBOOK.en.md`](../design-lab/SHARD_KEY_PLAYBOOK.en.md)
and [`../sharding-lab/SHARD_KEY_DESIGN.en.md`](../sharding-lab/SHARD_KEY_DESIGN.en.md).
Citus does not decide it for you.

### High availability is a separate matter

Open-source Citus defaults to **no shard replication (replication factor 1)**. If a worker
dies, its shards are unreachable. Exactly the same as sharding-lab's "when a shard dies,
even reads fail". For HA you need a streaming replica per worker and a failover setup
(managed Azure Cosmos DB for PostgreSQL does that for you - which is what you are paying
for).

**Distribution and high availability are different problems.** Changing tools does not
change that.

### A query without the shard key still scans everything

As `04-failure-demo` shows, a query without customer_id goes to every worker. The same as
middleware. Citus is more efficient because the partial aggregation happens on the
workers, but the nature of it - resources used in proportion to the number of shards - is
the same.

### Postgres only

Unlike the hand-rolled labs, which were built on MySQL, Citus only runs on Postgres. If
you are already on MySQL, this is a big decision; the migration cost is not negligible.

### Some SQL restrictions

Some queries spanning distributed tables (correlated subqueries, certain window functions)
are restricted or need rewriting. Close to "full Postgres", but not 100%.

---

## The conclusion of this repository

The same workload was built from splitting a single table all the way up to a distributed
database. These are the lessons that stay.

**1. Build it yourself and you understand everything - and maintain everything.**
sharding-lab built the routing, the resharding state machine, the circuit breaker and the
behaviour under failure. All of it was understood; maintaining those hundreds of lines and
the operational scripts for five years is another matter.

**2. Middleware removes the plumbing but does not hand you resilience.**
The routing code is gone, but the circuit breaker and the health checks are still your job.

**3. A distributed database does the most for you and locks you in the most.**
Cross-shard joins and distributed transactions come free; in exchange you are tied to
Postgres, and the distribution key and HA remain yours.

**4. None of them designs the distribution key or gives you high availability.**
Those two are questions of architecture, not of tooling. Which is why the work from
partitioning in db-partitioning-lab through SHARD_KEY_DESIGN to split-brain is worth
something whichever tool you end up using.

**The practical call**: in most cases the right move is not to build it yourself but to
use Vitess / Citus / ShardingSphere, because hand-rolled sharding has to be reshardable
after the person who wrote it has left. The value of these labs is not "port this into the
company" - it is **being able to evaluate a vendor and ask the right questions in an
architecture review**.
