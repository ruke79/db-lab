# Research Pointers: Mastodon

[日本語](pointers_mastodon.md) | [English](pointers_mastodon.en.md)

Listed in reading order. Read at least items 1-3 before filling in the worksheet.

## 1. The official scaling document (start here)

https://docs.joinmastodon.org/admin/scaling/

- The official position: there is no answer for the write path other than scaling Postgres
  vertically; **only the read path** is scaled out with hot read replicas.
- It gives the formula for connection counts (the pool sizes of web workers, background workers
  and the streaming service, summed).
- It states when to move to pgBouncer (around 200 connections).

**For stage 0 of the worksheet**: record pgBouncer and read replicas under "which mitigations are
already in use".

## 2. Architecture overview

https://softwaremill.com/the-architecture-of-mastodon/

- A Rails monolith. Postgres is the single source of truth; Redis is cache plus the Sidekiq queue.
- **Note**: the author points out that Sidekiq jobs do both reads and writes against the master,
  which limits how far read replicas can take you.

## 3. A real large-scale deployment (25TB+)

https://www.socallinuxexpo.org/scale/20x/presentations/how-tame-mastodon-lessons-postgresql-scale/

- An unnamed large instance: over 25TB, 15 replicas, 150GB of WAL per hour, and over 230 million
  transactions per hour on the primary alone.
- The "Big Table problem": the difficulty of adding columns, constraints and indexes to one huge
  table. It shows what hurts long before sharding enters the discussion.

## 4. The schema (real tables and columns)

https://github.com/mastodon/mastodon/blob/main/db/schema.rb

Key tables and columns, to use directly in stage 1 of the worksheet:

| Table | Key columns | Notes |
|---|---|---|
| `accounts` | `id` | all accounts, local and remote |
| `statuses` | `id`, `account_id`, `in_reply_to_account_id` | the fastest-growing table |
| `follows` | `account_id`, `target_account_id` | a bidirectional relationship |
| `favourites` | `account_id`, `status_id` | |
| `mentions` | `account_id`, `status_id` | |
| `notifications` | `account_id`, `activity_id` | an account's own inbox |

## 5. Disk and index issues (operational pain)

https://blog.thms.uk/2024/01/pg-repack-mastodon/

- Dead rows accumulating in `statuses`, cleaned up with pg_repack.
- Why it matters: **check whether the VACUUM problem recurs here as it did at Notion.**

---

## Running the pipeline against this service

```bash
cd pipeline
./setup_mastodon.sh          # a local instance with query logging
./generate_traffic.sh 30 30  # 30 accounts, 30 activities each
./run_pipeline.sh --table statuses --keys account_id,id --shards 8
```

## Questions to think about while filling in the worksheet

- Why does the official documentation insist that writes can only scale vertically? Is it related
  to the fact that most operators run a single instance?
- Within `statuses`, `account_id` (a user's own posts) competes with `id` (single lookups, such as
  a reply thread). Which dominates in real traffic?
- How does federation — where accounts and posts from other servers are cached in the local
  database — affect the choice of shard key? (remote accounts also have an `accounts.id`)
