# Service Evaluation Pipeline

[日本語](README.md) | [English](README.en.md)

Tooling that converts a real Postgres query log into the format `analyze_shard_key.py` reads.

```
Mastodon (or any other service) → Postgres query log → extract_pg_queries.py
                                                              ↓ JSONL
                                                    analyze_shard_key.py → verdict
```

## Try it quickly (no Docker)

```bash
python3 samples/generate_sample_log.py    # generate a synthetic log (one is already committed)
./run_pipeline.sh --dry-run --table statuses --keys account_id,id --shards 8
```

You will see `account_id` recommended and `id` disqualified straight away.

## Against a real Mastodon (Docker required)

```bash
./setup_mastodon.sh              # clone the official repo, start it, enable query logging
./generate_traffic.sh 30 30      # drive real traffic through the API (30 accounts x 30 activities)
./run_pipeline.sh --table statuses --keys account_id,id --shards 8
```

## Applying it to another service

`extract_pg_queries.py` is not Mastodon-specific. It parses the log of **any Rails or general
application** that Postgres writes with `log_statement='all'`.

```bash
python3 extract_pg_queries.py --log <any postgres log> --out out.jsonl --table <table>
python3 ../scripts/analyze_shard_key.py --log out.jsonl --keys <cand1,cand2> --shards 8
```

For a service too heavy to run locally, such as GitLab, read the published schema and complete only
stage 1 of the worksheet (deriving candidates). Skip stage 2 (quantitative scoring), or substitute
a log from your own staging environment.

## What the parser does (`extract_pg_queries.py`)

It joins the two lines Rails and friends emit for a prepared statement and substitutes the values
back in:

```
LOG:  execute <unnamed>: SELECT "statuses".* FROM "statuses"
      WHERE "statuses"."account_id" = $1 ORDER BY "statuses"."id" DESC LIMIT $2
DETAIL:  parameters: $1 = '542', $2 = '20'
```

↓

```json
{"op": "statuses.select", "filters": {"account_id": "542"}, "weight": 1}
```

**Limitations**: this is an approximate, regex-based parser. Only simple WHERE clauses (column =
value, joined by AND) are handled accurately; subqueries, complex ORs and JOIN ON clauses are
ignored. The goal is not complete SQL parsing but narrowing down shard key candidates quickly.

## Verification level

**Verified by running**: the full pipeline (parse → filter by table → score) was confirmed
end-to-end against a synthetic Postgres log of 3,000 statements based on Mastodon's real schema.
Parameter substitution, WHERE-clause extraction and INSERT column extraction were each confirmed
correct, reproducing the recommendation of `account_id` and the disqualification of `id`.

**Not verified**: starting the real Mastodon under Docker, the API calls in `generate_traffic.sh`,
and parsing a genuine production log — there was no execution environment with Docker and network
access, so only the script logic was checked.
