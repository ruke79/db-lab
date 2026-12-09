# Global secondary index (lookups by something other than the shard key)

## The problem: order_id alone cannot find a row

Every lookup so far needed a customer_id.

```
GET /api/orders/{id}?customerId=12345   <- the shard is only known with customerId
```

In practice, though, knowing only the order_id is far more common:

- searching by order number in an admin screen
- support looking up a customer's enquiry by order number
- a payment provider's webhook arriving with nothing but the order_id
- settlement and audit systems

Without the customer_id, **there is no telling which shard holds the row.** Either every
shard gets searched (scatter-gather — slow), or there has to be a separate index mapping
order_id to its shard. The latter is a global secondary index (GSI).

## The design decision: shard the mapping by order_id too

Where the mapping lives is the whole of GSI design. There were three options:

| Approach | Upside | Downside |
|---|---|---|
| One dedicated mapping database | Simple | That database is a single bottleneck and a single point of failure |
| Replicate to every shard | Fast reads | Every write updates every shard; it does not scale |
| **Shard the mapping by order_id as well** | Scales, no bottleneck | The circular dependency has to be untangled |

The third was chosen: it scales best, and it is what large-scale sharding does in practice.

### The circular dependency, and how it is broken

At first glance it looks like a contradiction:

- finding an order requires the mapping
- but the mapping is sharded too — so which shard holds the mapping?

The answer is to **route the mapping by order_id**. The order_id is a value already in
hand at lookup time, so the circle breaks.

```
                    order_id (known at lookup time)
                         │
          ring.resolve(str(order_id))   <- the mapping ring
                         │
                 the mapping's shard is decided (say shard2)
                         │
         SELECT customer_id FROM order_index WHERE order_id=?
                         │
                  the customer_id is in hand
                         │
          ring.resolve(str(customer_id))  <- the order ring (the existing one)
                         │
                 the order's shard is decided (say shard0)
                         │
         SELECT * FROM orders WHERE order_id=? AND customer_id=?
```

**Two routings, two queries.** That is the intrinsic cost of a lookup by anything other
than the shard key. A lookup that knows the customer_id finishes in one; one that knows
only the order_id needs this round trip.

The key point: the mapping's shard and the order's shard **may well differ**, because
hashing an order_id and hashing a customer_id give different answers. That is normal.

## The mapping table

Every shard carries this table (`order_index`):

```sql
CREATE TABLE order_index (
    order_id     BIGINT NOT NULL,
    customer_id  INT NOT NULL,      -- this is what finds the original order's shard
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (order_id)
);
```

Being sharded by order_id, a given `order_index` row lives on whichever shard
`ring.resolve(order_id)` points at — unrelated to the shard holding the order itself.

## Atomicity: the order first, the mapping second, a repair log on failure

The order INSERT and the mapping INSERT can land on different shards, so they cannot be
wrapped in one local transaction. It is the same problem as the stage-4 dual write, so it
gets the same answer:

1. Write the original order first (the customer_id shard).
2. Write the mapping (the order_id shard).
3. If the mapping write fails, record it in the repair log and still count the order as a
   success.

```
the order INSERT succeeds
     │
try the mapping INSERT
     ├─ success -> done
     └─ failure -> record into index_repair_log
                   (order_id and customer_id are stored)
                   repair replays it later
```

That way, a mapping shard being briefly dead does not stop orders from being created
(availability is kept). In exchange, a lookup by order_id may not find that order for a
while, because its mapping does not exist yet. That is the trade-off: **eventual
consistency**. The mapping does get created, eventually.

### Why the order is written first (the order matters)

Write the mapping first and a state becomes possible where the mapping exists but the
order does not. Then a lookup by order_id is told by the mapping that an order exists
while it does not — a worse situation, a dangling pointer.

Writing the order first makes the worst case "the order exists but cannot be found by
order_id yet", and since it can still be found by customer_id, that is the lesser evil.

## The non-shard-key lookups supported

### 1. A single lookup by order_id (using the GSI)

```
GET /api/orders/by-order-id/{orderId}
```

Mapping ring, customer_id, order ring, order. Two round trips, but it touches **exactly
two shards**.

### 2. A scatter-gather by status (no GSI, for comparison)

```
GET /api/orders/by-status/{status}
```

A status cannot be mapped — the values repeat and keep changing — so **every shard is
asked and the answers are merged.** This is the kind of lookup a GSI does not solve.

The two sit side by side to show that **a GSI is not a cure-all**. A unique key like
order_id is found precisely through the GSI, while a filter condition like status still
cannot escape scatter-gather.

## Performance comparison (scripts/compare_lookup.sh)

The cost of the three lookups:

| Lookup | Shards touched | Queries |
|---|---|---|
| By customer_id (the existing one) | 1 | 1 |
| By order_id (GSI) | 2 | 2 |
| By status (scatter-gather) | all (N) | N |

As shards are added, only the scatter-gather slows down, linearly. The GSI lookup stays at
2 no matter how many shards there are. That is what a GSI is worth.

## Limits (stated honestly)

- **The mapping is itself another sharded system.** A resharding has to reshard
  `order_index` too, which doubles the complexity.
- **The eventual-consistency window**: a lookup by order_id can fail until the mapping is
  repaired.
- **Resharding the mapping ring and the order ring independently** makes consistency
  harder still to manage. This lab keeps both rings in the same configuration to stay
  simple.
- A good share of that complexity is handled automatically by a distributed database such
  as Citus. The contrast is drawn in `citus-lab`.

## Levels of verification (stated honestly)

**Actually run (with mocked pools and router):**

- The circular dependency is resolved: the order_id ring and the customer_id ring are
  computed independently (confirmed over 20,000 keys on the real ring)
- A lookup by order_id touches exactly two shards (the mapping shard and the order shard)
- With the mapping shard down: the order succeeds and the repair log is recorded on the
  order's shard
- An unrepaired mapping makes the lookup return None (no dangling pointer)
- The repair replay is idempotent

**Routing parity across the three languages (actually run):**

- Routing by order_id and by customer_id agrees exactly across Python, Node and Spring
- Spring's GSI ring matches the reference parity file across 20,000 keys

**Not verified:**

- Behaviour against a real MySQL (only mocked pools were used)
- `backfill_index` performance on large data
- The actual response times from `compare_lookup.sh` (environment-dependent)
- Starting the Node and Spring apps for real (Spring's JUnit tests are also unrun in this
  environment)

## The order of use

```bash
# 1. Apply the mapping schema to the existing shards
./scripts/apply_repair_log_schema.sh   # includes order_index and index_repair_log

# 2. Backfill the mappings for existing orders (once, when adopting the GSI)
python3 scripts/backfill_index.py

# 3. Restart the app, then use lookups by order_id
curl http://localhost:8081/api/orders/by-order-id/12345

# 4. Compare the performance
./scripts/compare_lookup.sh 50

# 5. Check and run the mapping repairs
curl http://localhost:8081/api/admin/index-repairs
curl -X POST http://localhost:8081/api/admin/index-repairs/run
```

## Handling resharding (hardened)

Mapping writes go through `write_shards(order_id)`: during DUAL_WRITE, if order_id's v1
and v2 locations differ, the mapping is written to **both**. Moving the historical
mappings is `resharding/index_migrate.py`'s job, wired into the CLI's backfill, verify and
cleanup. Details in section 2 of `HARDENING.en.md`.

## Implemented in all three languages

The GSI was ported to **all three apps** — Python, Node and Spring. The gsi module in each:

- `python-app/app/gsi.py`
- `node-app/src/gsi.js`
- `spring-app/.../gsi/GlobalSecondaryIndex.java`

**Routing parity verified**: order_id=200 mapping to shard2 and customer=12345 ordering to
shard3 is identical in all three languages, and full parity over 20,000 keys matches the
reference. Whichever app writes a mapping, it lands on the same shard; whichever app reads
it, the answer is the same.

The three apps expose the same endpoints:

```
GET  /api/orders/by-order-id/{orderId}    # a GSI lookup (2 shards)
GET  /api/orders/by-status/{status}       # scatter-gather (every shard)
GET  /api/admin/index-repairs             # how many mappings are unrepaired
POST /api/admin/index-repairs/run         # run the mapping repairs
```
