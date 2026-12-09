# Multi-instance and two-physical-host verification

"Testing on two or more servers" splits into three layers. Here is what each layer, and
only that layer, can verify.

| Layer | Tool | What only this layer verifies | Two physical hosts needed? |
|---|---|---|---|
| (1) Multiple instances | `setup_multi_instance_mysql.sh` | Independent GTIDs per shard, the failure of one instance, a simultaneous snapshot across instances | No |
| (2) Containers | The existing docker-compose | (1) plus network isolation and replication topology | No |
| (3) Two physical hosts | `setup_two_hosts.sh` | **Real network latency and disconnects**, the loss of a whole machine | Yes |

**The point**: most of what was left "unverified" is solved by layer 1. Two physical
hosts are only needed when the network itself is the thing under test.

---

## (1) Multiple instances (on one machine)

```bash
bash scripts/setup_multi_instance_mysql.sh 5        # five mysqld instances (:13307-13311)
# config/shards.yml already defaults to 127.0.0.1:13307-13311, so nothing needs editing.
# The password is empty, though, so run apps and tools with SHARD_PASSWORD=.
```

Each instance has its own datadir, port, server_uuid and GTID — a genuinely separate server.

### Verified: the full resharding cycle (4 shards to 5)

Measured with `scripts/resharding_multi_instance.py` (about 20,000 rows per shard,
80,205 in total):

| Check | Result |
|---|---|
| V1 move ratio | **15,636/80,205 = 19.5%** (close to consistent hashing's theoretical 20%; modulo would be ~80%) PASS |
| V2 dual-write | 100 sampled rows exist **in both** the old and the new place (rollback possible) PASS |
| V3 total preserved | 80,205 to 80,205 PASS |
| V4 deleted == arrived | planned 15,636 / deleted 15,636 / held by shard4 **15,636** — an exact match PASS |
| V5 GSI lookups | 200 moved orders looked up: **200/0** PASS |

Backfill throughput: 31,576 rows (orders plus mappings) crossed the instance boundary in
**2.8 seconds** — 11,392 rows/s.

Final distribution: shard0=15,431 shard1=14,388 shard2=15,505 shard3=19,245 **shard4=15,636**

**The GSI moves a different set of rows than the orders do, and that was measured**:
orders route by customer_id, mappings by order_id, so the two moving sets do not
overlap — 15,636 orders moved, 15,940 mappings moved, different rows in each case.

### A trap found during the verification

The first run reported a move ratio of **79.7%** — modulo territory. The cause was not
the resharding logic but the fact that **the data had never been laid out according to
the ring in the first place**: the seeding assigned customer_id at random, so agreement
with the ring was about 25%, which is what random gives. Laid out by the ring's rule and
measured again, it comes to 19.5%.

The lesson: **measuring the move ratio presupposes that the current layout follows
ring_v1.** When experimenting on data copied over from production, failing to check that
assumption leads to misdiagnosing the resharding algorithm as broken.

### Verified: globally consistent backup (an earlier session)

A sequential backup produced 3 orphan mappings; the fenced backup matched completely at
80,187/80,187. The measured downtime was **1.41 seconds**. Details in
`CONSISTENT_BACKUP.en.md`.

---

## (3) Two physical hosts

```bash
./scripts/setup_two_hosts.sh check   <remote-host>      # preflight checks
./scripts/setup_two_hosts.sh setup   <remote-host> 2 2  # 2 local + 2 remote
./scripts/setup_two_hosts.sh latency <remote-host>      # measure the latency
```

What `setup` does: starts mysqld on both hosts (--bind-address=0.0.0.0), creates an
account for remote access, rsyncs the lab code, and **writes
config/shards.two-hosts.yml automatically as a mix of local and remote shards**.
(It does not touch `config/shards.yml`, which is the single-host template. Point apps and
tools at the new file with
`export SHARDS_CONFIG=<lab path>/config/shards.two-hosts.yml`.)
From there the existing tools — backup_consistent.py, resharding_multi_instance.py — run
unchanged on a setup with a network in the middle.

### Why `check` comes first

Most failures are not about the network but about **the SSH key and passwordless sudo**.
`check` goes through the ping RTT, SSH key authentication, `sudo -n`, the remote
architecture and the presence of mysqld in order, and prints the command that fixes each.

### What the latency measurement means

It measures the ICMP RTT and **a MySQL query round trip** separately. What an application
actually experiences is the latter.

The local baseline, measured: median **0.16-0.29ms**, p95 0.28-0.47ms. However much
slower a remote shard is than that is the real cost of the network, and work with many
round trips, like a backfill, slows down by **that gap times the number of trips**.

Above 20ms, `check` warns: `--quiesce-interval` in `backup_consistent.py` has to be
raised, or the quiesce check fails prematurely.

### Experiments only two physical hosts allow

```bash
# Cut off the remote shard at the network level (the machine is alive but unreachable)
ssh <remote-host> "sudo iptables -A INPUT -p tcp --dport 13307 -j DROP"
# -> Does the circuit breaker open? How does the backup's quiesce check fail?
ssh <remote-host> "sudo iptables -D INPUT -p tcp --dport 13307 -j DROP"   # restore

# Losing the whole machine (sleep, shutdown) - a different failure mode than killing a process
```

## Levels of verification

**Actually run**: all five resharding invariants in layer 1, the backup comparison, the
independent GTID progress per instance, and in `setup_two_hosts.sh` both `check`
(confirmed that the diagnosis works against an unreachable host) and `latency` (the local
measurement).

**Not verified**: running `setup_two_hosts.sh setup` on two real machines — there is no
remote machine in this environment. The script's syntax and the logic of each step were
checked, but a first run may well stop at SSH, sudo or a firewall, which is exactly why
`check` is designed to run first.
