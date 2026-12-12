# db-lab - labs on sharding and large data

[日本語](README.md) | [English](README.en.md)

From splitting a single table to implementing **application-level sharding** in three
languages, resharding it without downtime, then scaling it up and breaking it - all on
one local machine. This is not a set of essays: each lab starts at `docker compose up`
and ends with numbers you measured yourself.

```bash
./lab.sh doctor          # diagnose this machine (tools, resources, ports)
./lab.sh list            # list the labs
./lab.sh up partitioning # start one (it then prints what to do next)
```

## The five labs

| Lab | What it does | Containers |
|---|---|---|
| [`design-lab/`](./design-lab/README.en.md) | A 0-6 stage playbook for choosing a shard key, plus a tool that evaluates candidate keys quantitatively - and a pipeline that pulls query logs out of a real application (Mastodon) and feeds them to that evaluation | None |
| [`db-partitioning-lab/`](./db-partitioning-lab/README.en.md) | **Range / Hash / List** partitioning in PostgreSQL 16 and MySQL 8.0, compared against a non-partitioned table. "Pruning is not a substitute for an index" shows up here as a number | MySQL + PostgreSQL |
| [`sharding-lab/`](./sharding-lab/README.en.md) | Sharding that routes `customer_id` through a consistent hash to four independent MySQL instances, implemented three times over in **Spring Boot / FastAPI / Express**. Online resharding, a global secondary index, online schema migration, globally consistent backups, failure injection (53 tests) | 4-5 MySQL |
| [`citus-lab/`](./citus-lab/README.en.md) | Distributed PostgreSQL (Citus). When **the database itself** is distributed rather than the application, cross-shard joins and distributed transactions - things the hand-rolled version could not even express - become ordinary, and you see what you are locked into | Coordinator + 3 workers |
| [`scale-lab/`](./scale-lab/README.en.md) | Measurement without pass/fail. How the time of operational tasks grows when the row count goes up 10x (constant / linear / superlinear), A/B of server parameters, disk failure injection on a loop device | MySQL + PostgreSQL |

The order means something: **see "split one table" in db-partitioning-lab, choose a key
in design-lab, implement and break "split across instances" in sharding-lab, compare it
with "let the database do it" in citus-lab, then scale it in scale-lab.** Any one of them stands on its own. If the difference between
partitioning and sharding is still fuzzy, start at db-partitioning-lab; if you came for
how to pick a shard key, `SHARD_KEY_PLAYBOOK.en.md` in design-lab is the fastest way in.

## Getting started

```bash
git clone https://github.com/ruke79/db-lab
cd db-lab
./lab.sh doctor
```

`doctor` reports the missing tools (docker, python3, node, mvn, dmsetup, ...) and any
port collisions in one pass. Only docker and python3 are required; the rest depend on
which lab you run.

Ports avoid the standard numbers and sit inside 13000-15999, so they do not collide with
a MySQL on 3306 or a PostgreSQL on 5432 already installed on your machine. The
convention, and how to change it, is in [`PORTS.en.md`](./PORTS.en.md).

## What you get, and what you don't

What you get: real GTID replication lag, real circuit-breaker timing, real lock time of
a large `ALTER`, real InnoDB crash recovery, and the pass/fail record of traffic kept
flowing through a dual-write window.

What you don't: real intercontinental internet jitter, tens of thousands of concurrent
QPS, cloud IOPS throttling, months of media wear.

So no result here carries the label "this holds in production". It is recorded as
**"verified locally, to this degree of confidence"**. The numbers from scale-lab depend
on the hardware, so read them as ratios between comparable runs, never as absolute values.

## Languages of the documents

Each lab ships its documents twice: Japanese (`*.md`) and English (`*.en.md`).
Comments inside the code are in Japanese.

## License

MIT License — see [`LICENSE`](./LICENSE).
