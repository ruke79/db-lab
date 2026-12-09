# Expand/Contract migration

**The principle**: pass through a schema state in which both the old and the new code
work, and only then delete the old thing.
**What it is really about**: every stage can be rolled back on its own. Migrating in one
jump leaves no way back when something goes wrong. Splitting it into stages means there
is always a way home to "one step before now".

The worked example: `amount DECIMAL(12,2)` to `amount_cents BIGINT` — the classic type
change.

---

## The five stages and how each rolls back

| Stage | State | What it does | How it rolls back | Risk |
|---|---|---|---|---|
| 1 | EXPANDED | Add the new column | DROP the new column (nobody uses it, so it is safe) | Low — existing reads and writes are untouched |
| 2 | DUAL_WRITE | Write to both old and new | Stop writing to the new one (configuration only) | ★★ **the most accident-prone stage** |
| 3 | BACKFILLED | Backfill the existing data | Nothing to do (the filled data is harmless) | Watch the load (batches plus throttling) |
| 4 | READ_NEW | Read only the new column | **Revert the configuration — instant** | ★ this is the real "deploy" |
| 5 | CONTRACTED | Drop the old column | **None — point of no return** | The strictest gate |

## The framework (`expand_contract/`)

```
state.py      the state machine - forward gates + a one-step rollback (there is no skip API at all)
dualwrite.py  defensive dual writes + configuration-driven reads + tracking of legacy-column reads
backfill.py   idempotent batched backfill + resume from a checkpoint + parity checking
```

### Three subtle but important points in the design

**1. Authority follows the read configuration.**
"A failed write to the new column must not affect the main operation" is only half the
story at stage 2. Once reads move to the new column at stage 4, **authority flips**: now
a failed write to the *new* column should fail the request, and the *old* column is the
one to be defensive about. If the side being read goes quietly stale, users see stale
data.

**2. Dual writes continue throughout READ_NEW.**
That is the precondition for "stage 4 rolls back instantly by reverting a setting". Stop
writing the old column at the moment reads switch, and the old column is stale when the
rollback comes. The test `test_read_switch_rollback_serves_fresh_old_data` pins this
property down.

**3. The backfill's NULL filter protects the newer value.**
`WHERE new_col IS NULL` is not only about idempotence: it also guarantees that **a newer
value already written by the dual write is not overwritten by a stale old one**. In the
window where the backfill races live writes, the absence of that filter is silent data
corruption.

## The extra rule with N shards

With four shards, the stage-1 DDL happens four times. **Turning on dual writes while only
some shards have the column makes every write to the new column fail on the others.** So
the state machine tracks per-shard completion with `mark_ddl(EXPANDED, shard)` and refuses
to advance to DUAL_WRITE until every shard is done (`GateError`). The stage-5 DDL works
the same way.

The DDL itself runs through the existing `scripts/migrate_schema.py` (a per-shard version
table plus drift detection). This framework manages *when it is allowed to run*;
migrate_schema manages *the same order on every shard*.

## The stage-5 gate — "truly nobody references it" turned into code

Dropping the old column cannot be undone, so all three conditions are required:

1. **An observation period has passed** (`min_observe_seconds`) — long enough after READ_NEW.
2. **Zero reads of the old column within the observation window** — `LegacyReadTracker` is
   the evidence. If a batch job or a report that has not been migrated yet reads the old
   column, the counter stands and the gate refuses the drop. In production, expose that
   counter on `/metrics` and confirm the zero on a Grafana panel before proceeding.
3. **The exact confirmation phrase** — `CONTRACT <migration name>`.

## How it is used (pseudocode)

```python
ec = ExpandContract(name="amount_cents", old_col="amount", new_col="amount_cents",
                    shards=[...], path=Path("config/migration_amount_cents.json"))

ec.advance()                                  # -> EXPANDED
for s in ec.shards:
    run_ddl(s, "ALTER TABLE orders ADD amount_cents BIGINT NULL")
    ec.mark_ddl(EXPANDED, s)
ec.advance()                                  # -> DUAL_WRITE (the all-shards gate passes)

# the app: replace the write path with DualWriter.write(ec.state, write_old, write_new)

rep = backfill_shard(...)                     # per shard, overnight, batched and throttled
ec.advance(backfill_complete=rep.complete)    # -> BACKFILLED

bad = parity_check(sample_rows, "amount", "amount_cents", to_cents)
ec.advance(parity_ok=not bad)                 # -> READ_NEW (the moment of "deploy")

# ... a long enough observation period, the legacy counter confirmed at 0 ...
ec.advance(legacy_reads_in_window=0, observed_seconds=..., min_observe_seconds=...,
           confirm="CONTRACT amount_cents")   # -> CONTRACTED, then DROP COLUMN
```

If something goes wrong, `ec.rollback()` at any stage — exactly one step back.

## Levels of verification

**Actually run** (`tests/python/test_expand_contract.py`, all 20 passing):

- The four forward gates (shard DDL completeness / backfill report / parity / the three
  contract conditions)
- A one-step rollback at every stage, the refusal to roll back out of CONTRACTED, and the
  impossibility of skipping a stage (structurally, in the API)
- A defensive write failure not breaking the main operation, plus the failure count being recorded
- The flip of authority under READ_NEW (a new-side failure propagates, an old-side failure is contained)
- The old column being current after a rollback out of READ_NEW (the effect of continuing dual writes)
- Backfill idempotence / not overwriting the dual-written value / resuming from a checkpoint
- The parity check detecting both mismatches and backfill gaps (NULL)
- Contract being blocked while a legacy reference exists, and passing once it is gone

**Verified against a real MySQL 8.0** (`scripts/expand_contract_mysql.py`: MySQL installed
via apt, four shard databases, 20,000 rows each, the whole cycle measured):

| Stage | Measured |
|---|---|
| 1 EXPAND | ALTER ADD COLUMN at 20-25ms per shard |
| 2 DUAL_WRITE | A **real SQL error** (Unknown column) contained defensively; the main INSERT still committed |
| 3 BACKFILL | 80,001 rows in 4.0s (about 20,000 rows/s, batch 2000); the rerun processed 0 rows (idempotent); the dual-written value was not overwritten |
| 4 READ_NEW | Full parity check: 0 mismatches, switched over, **then the old column confirmed current after a rollback** |
| 5 CONTRACT | The gate refused while a legacy reference stood; after it passed, DROP COLUMN took 21-24ms |

Reproducing the environment: `sudo scripts/setup_local_mysql.sh` (no Docker needed — one
apt MySQL with four databases imitating shards, which is enough for verifying DDL and
backfills).

Two things the run turned up. (a) The backfill UPDATE belongs as a CASE batch UPDATE, not
`INSERT..ON DUPLICATE`: the latter fails over default values for NOT NULL columns. (b)
Using INSERT for the READ_NEW dual-write demo runs into an ordering dependency (a row has
to exist before it can be UPDATEd) — a fresh INSERT should set both columns in one
statement, and DualWriter belongs on the update path.

**What stays unverified**: behaviour on genuinely separate MySQL instances (per-shard
GTIDs, individual failures), and integrating this into the app's repository write path,
which stays at the level of an example.
