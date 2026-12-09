# Shard Key Design Lab

[日本語](README.md) | [English](README.en.md)

A decision guide and evaluation tool for choosing a shard key on a new project.

## Layout

```
design-lab/
├── SHARD_KEY_PLAYBOOK.md          # ★ The main document: a 0-6 stage decision guide
├── scripts/analyze_shard_key.py   # Quantitative scoring of candidate keys (Figma's "shadow readiness")
└── samples/ecommerce_workload.jsonl  # Sample workload, 20,000 queries
```

## Quick start

```bash
python3 scripts/analyze_shard_key.py \
  --log samples/ecommerce_workload.jsonl \
  --keys customer_id,order_id,seller_id,region --shards 8
```

Example output:

```
candidate           single-shard%   data skew   load skew   distinct
customer_id                 85.0%       1.03x       1.11x     12,676   <- recommended
order_id                    10.1%       1.07x       1.08x      2,022   x  access pattern mismatch
seller_id                   27.5%       1.07x       3.02x      2,123   x  hotspot
region                      82.8%       4.00x       3.98x          4   x  low cardinality
```

## Using your own query log

One query per JSONL line:

```json
{"op": "list_orders", "filters": {"customer_id": 123, "region": "JP"}, "weight": 1}
```

- `filters`: the columns and values that appear in that query's WHERE clause
- `weight`: how often it runs (defaults to 1)

Where to get them: slow query logs, APM traces (Datadog / New Relic), application-level query logs.

## Three traps this tool catches

1. **An even distribution does not make a good key.** `order_id` spreads perfectly at 1.07x,
   yet only 10% of queries land on a single shard, because queries do not filter on it.
2. **Data distribution is not load distribution.** `seller_id` is even on data at 1.07x,
   but one large seller pushes load skew to 3.02x.
3. **Never pick a winner on one metric.** `region` ranks second on single-shard rate at 82.8%,
   but it has only 4 distinct values, so it is disqualified.

## Evaluating a real service

A worksheet and a pipeline for applying the playbook to an actual open-source service.

```
worksheet/
├── EVALUATION_WORKSHEET.md   # ★ A general fill-in form (stages 0-6)
├── pointers_mastodon.md      # Reading order and schema summary for Mastodon
└── pointers_gitlab.md        # Reading order for GitLab (its real decision is public)

pipeline/
├── extract_pg_queries.py     # Postgres query log -> JSONL (the core logic)
├── setup_mastodon.sh         # Start Mastodon locally and turn on query logging
├── generate_traffic.sh       # Drive real traffic through the API
└── run_pipeline.sh           # Orchestrates the whole run (supports --dry-run)
```

Two suggested targets. They are opposites, so doing both gives you a contrast:

- **Mastodon** — you can run it locally and measure it. A case of "holding out without sharding".
- **GitLab** — a real "database sharding" team published what they decided. Evaluate first, then check your answer.

To try it quickly: `cd pipeline && ./run_pipeline.sh --dry-run`

## Verification level

**Verified by running**: four candidates scored against the 20,000-query sample, all three traps
reproduced, and the disqualification logic confirmed.

**Not verified**: behaviour against a real production query log (log formats differ per project).
