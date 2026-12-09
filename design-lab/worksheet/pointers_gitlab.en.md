# Research Pointers: GitLab

[日本語](pointers_gitlab.md) | [English](pointers_gitlab.en.md)

Listed in reading order. Read items 1-3 and fill in the worksheet **before** opening item 4 (the
answer). The exercise only works if you keep that order.

## 1. Scalability overview (official documentation)

https://docs.gitlab.com/ee/development/scalability.html

- A reference architecture sized for 50,000 users.
- It separates partitioning (by date, for tables such as `events` and `audit_events`) from sharding
  and explains both.
- **The key sentence**: GitLab itself points out that sharding immediately raises the question
  "if projects are split across databases, how do we read data that spans projects?"

## 2. Background (the first attempt, 2017)

https://medium.com/@gitlab/scaling-the-gitlab-database-c0972da3c754

- CPU was pinned at 70% at the time, and the diagnosis was not a lack of resources but a flood of
  inefficient queries.
- It states the order in which they evaluated options: query optimisation → connection pooler →
  load balancing → sharding.
- It contains the finding that **"GitLab.com's write load is in fact low, and most queries are
  read-only"**.

## 3. The sharding team's actual exploration (2021-2022)

https://about.gitlab.com/blog/2022/08/04/path-to-decomposing-gitlab-database-part1/

Read this far, then fill in stages 1-2 of the worksheet **without looking at the conclusion**.
The document narrates the exploration chronologically, so even a partial read is a hint. If you
can, read only the table of contents and write down what you would have done first.

## 4. Real table size data (quantitative grounding)

https://genboree.org/gitlab/help/architecture/blueprints/database_scaling/size-limits.md

Size statistics for the 30 largest tables as of June 2021 are public. For example, the
`deployments` table held 30GB of data plus 24 indexes, 123GB in total.
**Use these numbers to fill in stage 0 of the worksheet ("do maintenance jobs finish in time?").**

## 5. Schema

https://gitlab.com/gitlab-org/gitlab/-/blob/master/db/structure.sql

The full schema is enormous. The candidates most often discussed are `namespace_id`, `project_id`
and `group_id`. Understand GitLab's hierarchy (Group > Subgroup > Project > Issue / MR) before
reading it.

---

## Once you have read this far, fill in the worksheet

Complete stages 0-5 of `EVALUATION_WORKSHEET.md` before going on.

---

## 6. The real decision (open only after the worksheet is complete)

<details>
<summary>Expand — only after your worksheet is finished</summary>

https://about.gitlab.com/blog/2022/08/04/path-to-decomposing-gitlab-database-part1/ (conclusion)

> The original goal was horizontal sharding by top-level namespace. The application had never been
> designed with strict per-namespace tenancy boundaries, however, which made the problem very
> complex. We still believe it is the right long-term direction, but we needed to solve the scaling
> problem on a shorter timeline, so we first evaluated extracting tables into separate databases
> (vertical partitioning / functional decomposition).

In other words: **they had picked the candidate key (namespace_id), but validating the access
patterns — stage 2 here — revealed that existing joins crossed that boundary, and the plan
changed.**

They then moved to a multi-stage strategy: date-based **partitioning** for CI/CD data, and
functional **decomposition** for the database as a whole.

</details>

## Writing your comparison notes

Questions to guide the "GitLab only: check against the real decision" section of the worksheet:

- Did you list `namespace_id` as a candidate? If not, why — perhaps the hierarchy was not obvious
  from the public schema alone?
- Could your stage 2 scoring have caught "the tenancy boundary is not clean" in advance? (think
  about how you would spot joins crossing namespace boundaries in a query log)
- Did your stage 6 ADR capture a judgement like GitLab's — keep the long-term goal, change the
  short-term solution — or did you write it as a binary choice?
