# Port convention

[日本語](PORTS.md) | [English](PORTS.en.md)

Running the labs in this repository starts several MySQL and PostgreSQL containers at
once. If a MySQL (3306) or PostgreSQL (5432) that is already installed on your machine
overlaps with them, you lose time on "why won't it start". So the ports are decided in
one place.

## The rule

**Do not use standard ports. Put a `1` in front of the original number.**

| Original | This repository | What |
|---|---|---|
| 3306 | **13306** | MySQL |
| 5432 | **15432** | PostgreSQL |
| 3307-3311 | **13307-13311** | Shard MySQL |
| 3320-3321 | **13320-13321** | scale-lab MySQL |
| 5420-5421 | **15420-15421** | scale-lab PostgreSQL |
| 5440 | **15440** | Citus coordinator |

Everything lands inside 13000-15999, below the Linux default ephemeral port range
(32768-60999), so the kernel will not grab one at random either.

## Allocation table

Only ports actually opened on the host are listed. Ports that containers use to talk
to each other (the Citus workers, Mastodon's internal DB) cannot collide, so they are
left out.

| Port | Lab | Service | Environment variable |
|---|---|---|---|
| 13306 | db-partitioning-lab | MySQL | `PARTLAB_MYSQL_PORT` |
| 15432 | db-partitioning-lab | PostgreSQL | `PARTLAB_PG_PORT` |
| 13307 | sharding-lab | shard0 | `SHARD0_PORT` |
| 13308 | sharding-lab | shard1 | `SHARD1_PORT` |
| 13309 | sharding-lab | shard2 | `SHARD2_PORT` |
| 13310 | sharding-lab | shard3 | `SHARD3_PORT` |
| 13311 | sharding-lab | shard4 (added during resharding) | `SHARD4_PORT` |
| 13320 | scale-lab | MySQL for measurement | `SCALELAB_MYSQL_PORT` |
| 13321 | scale-lab | MySQL for failure injection (`--profile hw`) | `SCALELAB_HW_MYSQL_PORT` |
| 15420 | scale-lab | PostgreSQL for measurement | `SCALELAB_PG_PORT` |
| 15421 | scale-lab | PostgreSQL for failure injection (`--profile hw`) | `SCALELAB_HW_PG_PORT` |
| 15440 | citus-lab | Coordinator | `CITUS_COORD_PORT` |

The application HTTP ports are already distinct from each other: 8080 (Spring),
8081 (Python), 8082 (Node). design-lab starts no database of its own
(`pipeline/setup_mastodon.sh` uses Mastodon's compose, whose web appears on 3000).

## How to change them

Copy `.env.example` to `.env` in the lab's directory and edit the values.

```bash
cd sharding-lab
cp .env.example .env
$EDITOR .env
```

`.env` is in `.gitignore`. Adjust it for your machine and it will not be committed.

### docker compose

It reads the `.env` in the same directory automatically. Nothing else to do.

```bash
docker compose -f docker-compose-shards.yml up -d
```

### Applications and scripts

Unlike compose, they do not read `.env` automatically. Put it in the shell first.

```bash
cd sharding-lab
set -a; . ./.env; set +a
python3 -m uvicorn app.main:app     # the Python app
```

Every reader uses **the same variable name with the same default**. So it works on the
defaults without an `.env`, and once you write one, all of them follow it.

| Where it is read | Syntax |
|---|---|
| `docker-compose*.yml` | `${SHARD0_PORT:-13307}` (compose's own syntax) |
| `config/shards.yml` | Same syntax; the Python / Node loaders substitute it themselves |
| Spring `application.yml` | `${SHARD0_PORT:13307}` (Spring placeholder) |
| Python scripts | `os.environ.get(...)` |

## Why `${VAR:-default}` and `${VAR-default}` are kept apart

In `sharding-lab/config/shards.yml`, only the password uses `-` (no colon).

- `${VAR:-default}` - default if VAR is unset **or an empty string**
- `${VAR-default}` - default **only if VAR is unset**; an empty string stays empty

The mysqld started by `scripts/setup_multi_instance_mysql.sh` has an empty root
password. With `:-` there, `SHARD_PASSWORD=` would be read as "not set" and fall back
to `root_password`. The rule is the same one docker compose uses.

## Why the shard ports are the same for docker and multi-instance

There are two ways to start the shards.

```bash
docker compose -f docker-compose-shards.yml up -d      # (1) four containers
sudo ./scripts/setup_multi_instance_mysql.sh 4         # (2) four mysqld processes
```

Both start **at 13307**. So `config/shards.yml` works either way. Only the password
differs, which is why (2) is run like this:

```bash
SHARD_PASSWORD= python3 -m uvicorn app.main:app
```

Starting **both at once** collides, of course. Pick one.

## Checking for collisions

```bash
./lab.sh ports
```

It prints a table of who holds each port in the convention right now, and distinguishes
"a container of this lab already holds it" from "an unrelated process holds it". Ports
you moved away from the default through `.env` are marked with `*`.
