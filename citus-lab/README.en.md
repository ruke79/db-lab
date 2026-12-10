# The Citus lab - distributed PostgreSQL

[日本語](README.md) | [English](README.en.md)

Citus is a PostgreSQL extension. Unlike [`../sharding-lab/`](../sharding-lab/README.en.md),
where the application did the routing, here **the database itself is distributed**. The
application just throws SQL at Postgres.

The comparison of the three approaches, and the conclusion of this lab, are in
[`COMPARISON.en.md`](./COMPARISON.en.md).

> **Ports**: only the coordinator is published on the host, at 15440. The three workers
> live inside the container network, so they cannot collide with anything. To change it,
> `cp .env.example .env` and edit - the convention is in [`../PORTS.en.md`](../PORTS.en.md).

## What changes

Things the hand-rolled implementation could not even express become ordinary here.

- **Cross-shard joins**: a four-way join of customers ⋈ orders ⋈ order_items ⋈ products
- **Distributed transactions**: atomic writes across several workers (2PC)
- **Resharding without downtime**: one function, `rebalance_table_shards()`

In exchange you are tied to Postgres, and shard-key design and HA are still yours.

## Layout

```
citus-lab/
├── docker-compose.yml          # coordinator + 3 workers
├── init/01-citus-extension.sql # CREATE EXTENSION citus
├── sql/
│   ├── 01-schema.sql           # distributed / reference tables (co-location is the point)
│   ├── 02-seed.sql             # synthetic data
│   ├── 03-cross-shard-queries.sql   # the cross-shard query demos
│   └── 04-distributed-transactions.sql
├── scripts/
│   ├── 01-register-workers.sh  # register the workers
│   ├── 02-setup-tables.sh      # schema + data
│   ├── 03-query-demos.sh       # watch the plans through EXPLAIN
│   ├── 04-failure-demo.sh      # a worker goes down
│   ├── 05-rebalance-demo.sh    # rebalancing
│   └── verify.sh               # 5 assertions against a real cluster (see below)
└── COMPARISON.en.md            # the three approaches, and the conclusion
```

## Running it

```bash
docker compose up -d
./scripts/01-register-workers.sh
./scripts/02-setup-tables.sh
./scripts/03-query-demos.sh      # this is the part worth watching
```

`./lab.sh up citus` also starts it, and prints the next steps afterwards.

## The three table types

| Type | Function | What it is for |
|---|---|---|
| Distributed | `create_distributed_table` | A large table sharded by customer_id |
| Distributed + co-located | `colocate_with =>` | Keep one customer's data on one worker so joins stay local |
| Reference | `create_reference_table` | Replicate a small, frequently joined table to every worker |

Looking at `Task Count` in the EXPLAIN output of `03-query-demos.sh`, it should read:

- four-way join for a single customer → 1 (that is co-location working)
- the global aggregate → 32 (every shard, in parallel)

`scripts/verify.sh` is what asserts this is actually so (C1-C5).

## About versions

- Citus 14.0 (PostgreSQL 18) is the current release. This lab defaults to 13.0 (PG17) for
  stability.
- Still open source (Microsoft; parts under the Apache license).
- Image: `citusdata/citus:13.0`

Citus function names change between versions (`master_add_node` → `citus_add_node`, and
others). The names used here are the current ones as of 13.0. Moving to 14.0 (PG18) is a
matter of changing the image tag, but it is safer to check the release notes for changed
function signatures first.

## How far this is verified (an honest notice)

**Actually checked**

- The SQL schema (balanced parentheses, and Citus's PK requirement that the distribution
  key be part of the primary key)
- The named-query extraction (all five queries separate correctly)
- The syntax of every shell script

**Not checked**

- Actually starting a Citus cluster, registering workers, creating distributed tables
- The real execution plans of the cross-shard queries (`Task Count` and so on)
- The behaviour of 2PC distributed transactions

`scripts/verify.sh` is there to settle these on your own machine. Run it once the cluster
is up and it reports PASS / FAIL for five things: three workers registered, the three
tables in a single co-location group, `Task Count` of 1 versus N, the reference table
placed on every worker, and the atomicity of a rollback spanning workers.
