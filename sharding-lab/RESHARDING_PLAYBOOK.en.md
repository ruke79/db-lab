# The zero-downtime resharding playbook

How to grow from 4 shards to 5 **without taking the service down**.

## Why the order has to be this one

The hard problem at the centre of resharding is this:

> Moving data takes time. Writes keep arriving throughout.

So the shape is not "stop, move, start again". Instead, **send writes to both sides
first**, move the historical data afterwards, and switch reads over last.

```
  writes switch ─────────────────────────► reads switch
  (first)                                  (later)
     │                                        │
     │  during this window v2 is catching up  │
     └────────────────────────────────────────┘
```

Switch reads first and you cannot read data that has not been copied yet. Switch writes
all the way over first and v1 goes stale, which takes rollback away.
**Writes first, reads later** is the only safe order.

## The state machine

| State | Reads | Writes | Rollback | Notes |
|---|---|---|---|---|
| `STEADY` | v1 | v1 | — | Normal operation |
| `DUAL_WRITE` | v1 | v1 + v2 | Yes | New writes already exist on both sides |
| `VERIFIED` | v1 | v1 + v2 | Yes | The backfill and the verification passed |
| `CUTOVER` | **v2** | v1 + v2 | **Yes** | Reads switched. v1 is still current, so this is reversible |
| `COMPLETED` | v2 | v2 | No | Writes to v1 have stopped |
| `STEADY` | v2 promoted to v1 | | — | The ring is promoted after cleanup |

**Continuing to write to both sides during `CUTOVER` is the central safety device of this
design.** If something goes wrong once only reads have moved, reverting the state is the
whole recovery. No data repair is needed.

## The procedure

```bash
# 0. Preparation
docker compose -f docker-compose-shards.yml up -d
python3 scripts/seed_shards.py            # load the test data

# 1. Start the new shard (it is not in the ring yet, so it takes no traffic)
docker compose -f docker-compose-shard4.yml up -d

# 2. Analyse how much would move - is this worth doing at all?
python3 -m resharding.cli analyze

# 3. Begin dual-writing. From this moment new writes go to both sides.
python3 -m resharding.cli begin-dual-write --add-shard shard4
python3 -m resharding.cli plan            # check what goes where

# 4. Backfill the historical data (the stage that takes a long time)
python3 -m resharding.cli backfill

# 5. Verify - nothing passes unless missing is 0
python3 -m resharding.cli verify

# 6. Cut over - reads move to v2. If anything breaks, rollback is immediate
python3 -m resharding.cli cutover

#    (Observe here, for as long as it takes. Hours or days are both fine.)

# 7. Complete - stop writing to v1
python3 -m resharding.cli complete

# 8. Clean up - delete the rows left in the old places and promote the ring
python3 -m resharding.cli cleanup --yes
```

To walk the whole thing stage by stage, pausing in between:

```bash
./scripts/run_resharding_demo.sh
```

## How "no downtime" is actually checked

From another terminal, keep traffic flowing throughout the resharding:

```bash
./scripts/traffic.sh 300
```

The script does a **write-then-read** on every request: it creates an order, immediately
reads that same order back, and counts a failure if the read misses.

That is the most fragile point in a resharding. The read target changes at the moment of
cutover, and if the primary shard for writes is out of step with the read target, the
result is "the data I just wrote cannot be read".

This lab's code prevents that by holding `writeShards[0] == readShard` as an invariant.
The write order flips automatically at cutover:

```
DUAL_WRITE : read=shard0  write=[shard0, shard4]   <- primary shard == read target
CUTOVER    : read=shard4  write=[shard4, shard0]   <- flipped, and still in step
```

## What the verification looks at

```
missing    : a row that should be at its v2 destination is not there  -> cutting over loses data. Never allowed
mismatched : present on both sides but the contents differ            -> a signal of a dual-write bug
stale      : still sitting in the wrong place by v2's reckoning       -> normal. This is what cleanup removes
```

Plenty of `stale` is **normal**: the backfill copies and never deletes. Leaving the
originals in place is what keeps rollback possible.

## Rollback

During `DUAL_WRITE` / `VERIFIED` / `CUTOVER`:

```bash
python3 -m resharding.cli rollback
```

Reads and writes both return to v1. Since v1 stayed current the whole time, **no data
recovery is required.** The data copied into v2 remains, but drops out of the ring and
takes no traffic.

After `COMPLETED`, writes to v1 have been cut, so a simple rollback is not available;
undoing it needs a backfill in the opposite direction. **Run complete only after
observing for long enough.**

## Known limitations

### The auto_increment offset strategy does not survive resharding

Stage 2 avoided id collisions between shards with `auto_increment_increment=4` and
`offset=1..4`. With five shards there are only four residue classes, so there is no
unique offset left for the fifth.

This lab sidesteps it by starting shard4's `AUTO_INCREMENT` at a billion. **In production
this is exactly why people use a shard-independent ID generator such as Snowflake or
ULID.**

### Rows updated during the backfill

This lab's backfill uses `INSERT ... ON DUPLICATE KEY UPDATE`, so it is safe to rerun, but
a narrow race does exist in theory: a row read by the backfill, then updated by a dual
write, then overwritten by the backfill afterwards.

The lab's data is mostly order creation, so the problem never surfaces; in an
update-heavy domain, either run `verify` repeatedly after the backfill, or use a backfill
driven by a change log (CDC). The `mismatched` category in `verify` exists precisely to
catch this.

### A single coordinator

`migration_state.json` sits on disk and the app polls it. With several app instances, the
state propagates with a lag of up to one polling interval (2 seconds by default).

During that lag some instances can be at `DUAL_WRITE` while others are at `CUTOVER`.
Both states write to both sides, so the data is safe, but the read target disagrees for a
moment. In production, shorten the propagation with an etcd or Consul watch, and leave a
pause longer than the polling interval between transitions.
