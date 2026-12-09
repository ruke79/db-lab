# Sharding lab — three language implementations

Application-level sharding that routes `customer_id` across four independent MySQL
instances by consistent hashing, implemented three times: **Spring Boot, Python
(FastAPI) and Node.js (Express)**.

The reasoning behind the shard key is in
[`SHARD_KEY_DESIGN.en.md`](./SHARD_KEY_DESIGN.en.md).

> **Ports**: shard0 through shard4 use 13307-13311. The ports are the same whether the
> shards come up under docker or under `setup_multi_instance_mysql.sh`, so
> `config/shards.yml` works as it is (a multi-instance setup only has an empty password,
> so prefix commands with `SHARD_PASSWORD=`). To change them, `cp .env.example .env` and
> edit — the convention is in [`../PORTS.en.md`](../PORTS.en.md). The apps do not read
> `.env` by themselves, so load it with `set -a; . ./.env; set +a` before running.

## The hardening documents

- [`MULTI_HOST.en.md`](./MULTI_HOST.en.md) — multi-instance and two-physical-host verification (the resharding cycle, measured)
- [`GLOBAL_SECONDARY_INDEX.en.md`](./GLOBAL_SECONDARY_INDEX.en.md) — lookups by something other than the shard key (order_id to order)
- [`EXPAND_CONTRACT.en.md`](./EXPAND_CONTRACT.en.md) — the five-stage state machine for online schema migration (20 tests)
- [`CONSISTENT_BACKUP.en.md`](./CONSISTENT_BACKUP.en.md) — globally consistent backup (a fence plus a simultaneous snapshot): design and verification
- [`HARDENING.en.md`](./HARDENING.en.md) — the router snapshot, GSI under resharding, the tests, the verification runners, observability, backup, pools and schema
- [`INTERVIEW_QA.en.md`](./INTERVIEW_QA.en.md) — 16 senior interview questions grounded in this lab
- `./run_tests.sh` — the whole suite (42 Python and 11 Node tests, run and confirmed)

## Layout

```
sharding-lab/
├── SHARD_KEY_DESIGN.en.md       # the shard key design document
├── docker-compose-shards.yml    # four independent MySQL instances (shard0-shard3)
├── mysql-shards/init/           # the schema common to every shard
├── config/shards.yml            # the shard configuration shared by Python, Node and the coordinator
│                                #   (ports and credentials are overridden through .env - see ../PORTS.en.md)
├── config/migration_state.json  # the resharding state (the coordinator updates it, the apps poll it)
├── spring-app/                  # Spring Boot  (port 8080)
├── python-app/                  # FastAPI      (port 8081)
├── node-app/                    # Express      (port 8082)
├── resharding/                  # the resharding coordinator CLI (including repair)
├── chaos/inject.sh              # failure injection (kill / freeze / partition)
├── tests/run_scenarios.sh       # automatic verification of the failure scenarios
└── scripts/
    ├── verify_routing_parity.sh # verify that the three ring implementations agree, without a database
    ├── compare_apps.sh          # compare the three running apps at runtime
    ├── test_distribution.sh     # generate in bulk, then check the distribution
    ├── seed_shards.py           # load test data in bulk
    ├── run_resharding_demo.sh   # walk the whole resharding stage by stage
    └── traffic.sh               # verify no downtime during a resharding (write-then-read)
```

The three apps listen on different ports, so they can all be **running at once** and the
same `customer_id` can be compared directly across them.

## Do the three implementations really behave identically?

It is the most important part of this lab, so it was actually verified.

```bash
./scripts/verify_routing_parity.sh 20000
```

Across 20,000 keys, the routing results of the Java, Python and Node rings **agree
entirely** — including the 69 keys that take the wrap-around path, and including the
redistribution after a shard is added.

The traps that had to be handled in each language to make them agree:

| Language | The trap | The fix |
|---|---|---|
| Java (the reference) | Reads MD5's first 8 bytes as a signed long, so **half the hashes are negative** | — |
| Python | `int` has arbitrary precision and is always positive, so the ring sorts differently | Subtract 2^64 when the value is at least 2^63, reproducing the signed reading |
| Node | `Number` is only exact to 53 bits, so the low bits are lost **silently** | Use `BigInt.asIntN(64, ...)` |

All three also have to reproduce the meaning of `TreeMap.ceilingEntry` — the first element
at or above h, wrapping around when there is none — in their own idiom.

## Running it

```bash
# 1. Start the four shards
docker compose -f docker-compose-shards.yml up -d

# 2. Start the three apps, each in its own terminal
cd spring-app && mvn spring-boot:run                        # :8080
cd python-app && pip install -r requirements.txt && uvicorn app.main:app --port 8081
cd node-app   && npm install && npm start                   # :8082

# 3. Compare them at runtime
./scripts/compare_apps.sh 50
```

## How the implementations differ in design

The routing **result** is identical; the way routing is **implemented** differs by
language.

- **Spring**: `AbstractRoutingDataSource` with a `ThreadLocal(ShardContext)`. It looks
  like a single `DataSource`, and the real target database is decided when the query
  runs. The advantage is that existing JDBC code barely changes.
- **Python and Node**: the connection pool is selected explicitly by shard id. In an async
  environment, anything ThreadLocal-like risks the context getting mixed up and **a write
  landing on the wrong shard**, so it was avoided deliberately. In exchange, the routing is
  visible in the code and easier to debug.

## The effect of resharding, checked in advance

The share of data that has to move when the shards go from four to five, over 20,000 keys:

| Approach | Data moved |
|---|---|
| Static modulo (`% 4` to `% 5`) | **80.00%** |
| Consistent hashing (150 vnodes) | **19.89%** (theoretically 1/5 = 20%) |

The next stage carries that out on real database data, and goes as far as whether the
resharding can be done without downtime.

## Zero-downtime resharding

Growing from four shards to five without taking the service down. The procedure and the
reasoning are in [`RESHARDING_PLAYBOOK.en.md`](./RESHARDING_PLAYBOOK.en.md).

```bash
docker compose -f docker-compose-shard4.yml up -d
python3 scripts/seed_shards.py
./scripts/run_resharding_demo.sh        # advance stage by stage, pausing in between
./scripts/traffic.sh 300                 # (in another terminal) confirm there is no downtime
```

The central idea is to **send writes to both sides first and hand reads over later**.

| State | Reads | Writes | Rollback |
|---|---|---|---|
| `STEADY` | v1 | v1 | — |
| `DUAL_WRITE` | v1 | v1 + v2 | Yes |
| `VERIFIED` | v1 | v1 + v2 | Yes |
| `CUTOVER` | **v2** | v1 + v2 | **Yes** |
| `COMPLETED` | v2 | v2 | No |

Because writes keep going to v1 even during `CUTOVER`, a problem only needs the state
reverted. Needing no data recovery is the heart of the design.

## Failure: prevention, occurrence, recovery

Verifying sharding's real value — **failure isolation** — in practice. The list of
scenarios and the reasoning are in
[`FAILURE_SCENARIOS.en.md`](./FAILURE_SCENARIOS.en.md).

```bash
./scripts/apply_repair_log_schema.sh   # apply the repair-log table (once)
./tests/run_scenarios.sh               # verify the scenarios automatically, asserting the expected behaviour
./chaos/inject.sh kill shard2          # inject a failure by hand
./chaos/inject.sh restore shard2
```

| Phase | Items |
|---|---|
| Prevention | Connection timeouts, a circuit breaker per shard, a health check that reports partial failure, the dual-write repair log |
| Occurrence | A shard stopped (`kill`), stalled (`freeze`), or cut off (`partition`) |
| Recovery | The circuit closing by itself, replaying the repair log (`repair`), rolling the resharding back |

The point is that **the breaker is independent per shard**. Share one and a single shard's
failure blocks everything. This is also where it becomes clear why `freeze` is more
dangerous than `kill`: TCP connects, nothing answers, and everything waits for the
timeout.
