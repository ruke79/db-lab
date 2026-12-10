# The partitioning lab

[日本語](README.md) | [English](README.en.md)

Build **Range / Hash / List** partitioning in PostgreSQL 16 and MySQL 8.0, then compare
query speed against a non-partitioned baseline table on a large dataset.

> **Ports**: MySQL uses 13306, PostgreSQL 15432, so they do not overlap with a MySQL
> (3306) or PostgreSQL (5432) already installed on your machine. To change them,
> `cp .env.example .env` and edit - the convention is in [`../PORTS.en.md`](../PORTS.en.md).

## Layout

```
db-partitioning-lab/
├── docker-compose.yml
├── postgres/init/          # schema that runs automatically on the container's first start
│                           #   (baseline / range / hash / list)
├── mysql/init/             # the same thing in MySQL syntax
├── scripts/
│   ├── generate_data.py    # generates a CSV of synthetic orders
│   ├── load_postgres.sh    # CSV -> the four PostgreSQL tables
│   ├── load_mysql.sh       # CSV -> the four MySQL tables
│   ├── benchmark.py        # 4 queries x 4 tables, compared by execution time
│   └── requirements.txt
└── data/                   # where the CSV lands (mounted into the containers as /data)
```

## The order to run it in

```bash
# 1. Start the databases (on the first start, the init scripts create the schema)
docker compose up -d
docker compose ps   # wait until they are healthy

# 2. Generate the data - skipping this makes step 3 fail
#    Writes data/orders_data.csv (5,000,000 rows by default, 1-2 minutes).
#    This directory is mounted into the containers as /data.
python3 scripts/generate_data.py
ROWS=1000000  python3 scripts/generate_data.py    # lighter
ROWS=20000000 python3 scripts/generate_data.py    # larger

# 3. Load
./scripts/load_postgres.sh
./scripts/load_mysql.sh

# 4. Benchmark
pip install -r scripts/requirements.txt --break-system-packages   # for a local Python
python3 scripts/benchmark.py
```

`./lab.sh up partitioning` also starts it, and prints the next steps afterwards.

## Two things worth knowing (both came out of measurement)

### 1. Pruning is not a substitute for an index

`orders_hash` was missing an index on `customer_id`. Measured at 20,000,000 rows:

| Query | baseline | range | **hash** | list |
|---|---|---|---|---|
| point_lookup_by_customer | 0.2 ms | 0.3 ms | **52.5 ms** | 0.3 ms |

On the one query where hash should have been fastest, it was 200x slower. The cause is
not the partitioning, it is the index. `PRIMARY KEY (id, customer_id)` has **`id` as its
leading column**, so it cannot serve `WHERE customer_id = ?`. Pruning narrowed the scan
to a single partition (2.5M rows) and then read all of it. A seq scan of 2.5M rows is
about 52ms - the number lines up exactly.

`idx_hash_customer_id` is now in place and the comparison is fair. The lesson stays:
**partition pruning only narrows the range you read; how you find a row inside that
range is still decided by an index.**

> **If you already started the containers and loaded the data**, the init scripts only
> run on first start, so the index is not created for you. There is no need to reload the
> data - just add the index:
> ```bash
> docker exec -i partlab-postgres psql -U lab -d partlab \
>   -c "CREATE INDEX IF NOT EXISTS idx_hash_customer_id ON orders_hash (customer_id);"
> docker exec -i partlab-mysql mysql -uroot -proot_password partlab \
>   -e "ALTER TABLE orders_hash ADD INDEX idx_hash_customer_id (customer_id);"
> ```

### 2. Loading into MySQL is slower than into PostgreSQL (this is normal)

Same CSV, yet `load_mysql.sh` takes far longer than `load_postgres.sh`. Not a bug.

- InnoDB is a **clustered index**, so loading *is* insertion into a B+ tree, and three
  secondary indexes are updated per row. That random I/O dominates.
- If the secondary indexes **do not fit in the buffer pool**, it drops to random disk
  I/O. The default 512M assumes 5M rows; at 20M rows it is not enough.
- PostgreSQL's `COPY` appends to a heap, which does the same job far more cheaply.

On top of that, both scripts copy from baseline into range / hash / list, so there are
**three more passes**: 20M rows means 80M inserts in practice.

To make it faster:

```bash
# Raise the buffer pool and recreate the container (data stays in the volume)
cp .env.example .env
sed -i 's/^PARTLAB_MYSQL_BUFFER_POOL=.*/PARTLAB_MYSQL_BUFFER_POOL=4G/' .env
docker compose up -d
```

`load_mysql.sh` already sets `sql_log_bin=0`, `unique_checks=0` and
`foreign_key_checks=0` on the session, cutting the costs that can be cut without
spending more memory.

If all you want is to see the effect of partitioning, **5,000,000 rows is enough.**
(`ROWS=5000000 python3 scripts/generate_data.py`)

## What you end up comparing

| Query | Partitioning that wins | Why |
|---|---|---|
| Range query over one month | Range | Scans only that month's partition (partition pruning) |
| Single-row lookup by customer_id | Hash | Data spreads evenly over 8 partitions, so each one is small |
| Filter by region | List | Scans only that region's partition |
| GROUP BY over everything | None (all lose) | Every partition has to be read, so partitioning buys almost nothing |

In PostgreSQL, running `EXPLAIN (ANALYZE, BUFFERS) SELECT ...` yourself shows
`Partitions removed` and how many partitions were actually scanned. In MySQL, the `Extra`
column of `EXPLAIN SELECT ...`, or `EXPLAIN PARTITIONS SELECT ...` (8.0 includes a
partitions column in EXPLAIN), shows the same thing.

## The difference that matters: what each one does with a value it does not accept

- **PostgreSQL**: `PARTITION ... DEFAULT` creates a partition that also accepts values
  not in the list. That is what `orders_list_other` is for in this lab.
- **MySQL**: LIST partitioning has no notion of a default or catch-all partition.
  Inserting a value that is not in the list is an **error**.

To see it for yourself:

```bash
INCLUDE_UNKNOWN_REGION=1 python3 scripts/generate_data.py
./scripts/load_postgres.sh   # succeeds (the rows land in orders_list_other)
./scripts/load_mysql.sh      # fails at the orders_list step (intended)
```

## The next step

This environment is reused as-is by [`../sharding-lab/`](../sharding-lab/README.en.md).
It is the same `orders` domain, which is what makes the difference visible there between
**splitting one table** (partitioning) and **splitting across instances** (sharding).

- The range-partitioned table - compare with designing a range-based shard key
- The hash-partitioned table - the reference point for comparing with consistent hashing
- The list-partitioned table - the groundwork for a region-based sharding design
