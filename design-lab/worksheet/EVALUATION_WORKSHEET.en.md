# Service Evaluation Worksheet

[日本語](EVALUATION_WORKSHEET.md) | [English](EVALUATION_WORKSHEET.en.md)

A form to fill in when applying stages 0-6 of `SHARD_KEY_PLAYBOOK.md` to a real service.
Fill one in for Mastodon and one for GitLab; for GitLab, **check your answer against the real
decision** at the end.

How to use: copy this file to `worksheet_mastodon.md` and `worksheet_gitlab.md`, then fill them in.

---

## Target: _______________

**Where to start reading** (read that service's pointer document first):

- Mastodon → `pointers_mastodon.md`
- GitLab → `pointers_gitlab.md`

---

## Stage 0 — Do you actually need sharding?

| Check | Answer | Evidence (source) |
|---|---|---|
| Is there vertical headroom left on a single instance? | | |
| Do maintenance jobs (backup / VACUUM / schema change) finish in their window? | | |
| Is the ceiling on write IOPS, or on reads? | | |
| Which mitigations are already in use (cache / replica / vertical partitioning)? | | |

**Stage 0 conclusion**: (continue the sharding discussion, or is another solution first?)

---

## Stage 1 — Derive candidate keys

What is the natural unit in this service across which data never mixes?

| Candidate | Tables / domain it applies to | Why it is a candidate |
|---|---|---|
| | | |
| | | |
| | | |

**Consider Figma's approach**: should every table share one key, or is a different key per table
group (colo) more natural here?

---

## Stage 2 — Quantitative scoring (run the pipeline)

```bash
cd pipeline
./run_pipeline.sh --table <table> --keys <cand1,cand2,...> --shards <assumed shard count>
```

If you have no real log, start with `--dry-run` to learn the tool.

### Record the results

| Candidate key | Single-shard % | Data skew | Load skew | Distinct keys | Verdict |
|---|---|---|---|---|---|
| | | | | | |
| | | | | | |

### Cross-shard queries (from the tool's output)

| Query / operation | Share | Candidate absorption strategy |
|---|---|---|
| | | |

---

## Stage 3 — Immutability and the future

| Question | Answer |
|---|---|
| Can the candidate key's value change? | |
| Could admin or analytics requirements break this key? | |
| Is search needed? (if so, split it into a separate system) | |

---

## Stage 4 — Absorbing cross-shard queries

Assign each cross-shard query from stage 2 to a handling strategy.

| Query | Strategy (GSI / search engine / analytics DB / reference table / allow) | Notes |
|---|---|---|
| | | |

---

## Stage 5 — Logical and physical shard plan

- Expected maximum physical shard count: ______
- Logical shard count (10-50x physical, a power of two recommended): ______
- Can Figma's approach (logical sharding via views first) be applied here?

---

## Stage 6 — Draft ADR

```markdown
# ADR: shard key evaluation for [service]

## Context
(summary of the stage 0 conclusion)

## Measurement (real or estimated query log, assuming N shards)
(summary of the stage 2 table)

## Decision
(the recommended key and why)

## Cross-shard queries to absorb
(summary of the stage 4 table)

## What cannot be undone
(the immutability issues raised in stage 3)
```

---

## GitLab only: check against the real decision

GitLab published this judgement. Open the section below **only after** your worksheet is complete.

<details>
<summary>GitLab's actual decision (expand)</summary>

In 2021 GitLab formed a "database sharding" team and first examined horizontal sharding by
top-level namespace. The application had never been designed with strict per-namespace tenancy
boundaries, however, which made the problem very complex. In the short term they therefore chose
**vertical partitioning (functional decomposition)** — extracting loosely coupled groups of tables
into separate databases. They still considered namespace sharding the right long-term direction.

Reference: the links in `pointers_gitlab.md` lead to the original text.

</details>

**Comparison notes**: did your stage 1 candidates include "namespace", as GitLab's did? Could you
have anticipated the problem they hit — that the tenancy boundary was not clean?

---

## Final self-assessment

- [ ] At stage 0, I could judge whether sharding was genuinely warranted
- [ ] I could compare candidate keys quantitatively and justify the choice
- [ ] I could identify cross-shard queries and propose how to absorb them
- [ ] (GitLab only) I could explain the gap between the real decision and my own
