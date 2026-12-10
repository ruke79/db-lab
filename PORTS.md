# ポートの規約

[日本語](PORTS.md) | [English](PORTS.en.md)

このリポジトリのラボを動かすと MySQL と PostgreSQL のコンテナが同時に何台も立つ。
そこへ作業機にすでに入っている MySQL（3306）や PostgreSQL（5432）が重なると、
「なぜ起動しないのか」で時間を落とす。だからポートは一か所で決めておく。

## 原則

**標準ポートを使わない。元の番号の前に `1` を付ける。**

| 元 | このリポジトリ | 何 |
|---|---|---|
| 3306 | **13306** | MySQL |
| 5432 | **15432** | PostgreSQL |
| 3307〜3311 | **13307〜13311** | シャードの MySQL |
| 3320〜3321 | **13320〜13321** | scale-lab の MySQL |
| 5420〜5421 | **15420〜15421** | scale-lab の PostgreSQL |
| 5440 | **15440** | Citus のコーディネータ |

すべて 13000〜15999 に収まる。Linux の既定の一時ポート範囲（32768〜60999）より
下なので、カーネルが勝手に取っていくこともない。

## 割り当て表

ホストに実際に開くポートだけを書いた。コンテナ同士だけで話すポート
（Citus のワーカ、Mastodon の内部 DB など）は衝突の対象にならないので外した。

| ポート | ラボ | サービス | 環境変数 |
|---|---|---|---|
| 13306 | db-partitioning-lab | MySQL | `PARTLAB_MYSQL_PORT` |
| 15432 | db-partitioning-lab | PostgreSQL | `PARTLAB_PG_PORT` |
| 13307 | sharding-lab | shard0 | `SHARD0_PORT` |
| 13308 | sharding-lab | shard1 | `SHARD1_PORT` |
| 13309 | sharding-lab | shard2 | `SHARD2_PORT` |
| 13310 | sharding-lab | shard3 | `SHARD3_PORT` |
| 13311 | sharding-lab | shard4（リシャーディングの増設分） | `SHARD4_PORT` |
| 13320 | scale-lab | 計測用 MySQL | `SCALELAB_MYSQL_PORT` |
| 13321 | scale-lab | 障害注入用 MySQL（`--profile hw`） | `SCALELAB_HW_MYSQL_PORT` |
| 15420 | scale-lab | 計測用 PostgreSQL | `SCALELAB_PG_PORT` |
| 15421 | scale-lab | 障害注入用 PostgreSQL（`--profile hw`） | `SCALELAB_HW_PG_PORT` |
| 15440 | citus-lab | コーディネータ | `CITUS_COORD_PORT` |

アプリケーションの HTTP ポートは 8080（Spring）・8081（Python）・8082（Node）で
すでに互いに分かれている。design-lab は DB を立てない（`pipeline/setup_mastodon.sh` が
Mastodon 側の compose を使い、その web が 3000 に出る）。

## 変える方法

ラボのディレクトリで `.env.example` を `.env` にコピーして値を直す。

```bash
cd sharding-lab
cp .env.example .env
$EDITOR .env
```

`.env` は `.gitignore` にある。各自の環境に合わせて直してもコミットされない。

### docker compose

同じディレクトリの `.env` を自動で読む。ほかの作業は要らない。

```bash
docker compose -f docker-compose-shards.yml up -d
```

### アプリケーションとスクリプト

compose と違って `.env` を自動では読まない。シェルに入れてから実行する。

```bash
cd sharding-lab
set -a; . ./.env; set +a
python3 -m uvicorn app.main:app     # Python アプリ
```

読む側はすべて **同じ変数名に同じ既定値** を書いている。だから `.env` を作らなくても
既定値でそのまま動き、作れば全部がそれに追従する。

| 読む場所 | 書き方 |
|---|---|
| `docker-compose*.yml` | `${SHARD0_PORT:-13307}`（compose の既定の文法） |
| `config/shards.yml` | 同じ文法。Python / Node のローダが自分で置換する |
| Spring `application.yml` | `${SHARD0_PORT:13307}`（Spring のプレースホルダ） |
| Python スクリプト | `os.environ.get(...)` |

## `${VAR:-既定値}` と `${VAR-既定値}` を使い分ける理由

`sharding-lab/config/shards.yml` では、パスワードだけ `-`（コロンなし）を使っている。

- `${VAR:-既定値}` — VAR がない、または **空文字列なら** 既定値
- `${VAR-既定値}` — VAR が **ないときだけ** 既定値。空文字列は空のまま

`scripts/setup_multi_instance_mysql.sh` で立てた mysqld は root のパスワードが
空文字列だ。ここで `:-` を使うと `SHARD_PASSWORD=` が「設定なし」と解釈されて
`root_password` に戻ってしまう。docker compose と同じ規則にしてある。

## シャードのポートが docker と multi-instance で同じ理由

シャードは二つの方法で立てられる。

```bash
docker compose -f docker-compose-shards.yml up -d      # (1) コンテナ 4 台
sudo ./scripts/setup_multi_instance_mysql.sh 4         # (2) mysqld のプロセス 4 つ
```

どちらも **13307 から** 使う。だからどちらで立てても `config/shards.yml` を
そのまま使える。違うのはパスワードだけなので、(2) はこう実行する。

```bash
SHARD_PASSWORD= python3 -m uvicorn app.main:app
```

二つを **同時に** 立てれば当然ぶつかる。片方だけにする。

## 衝突の確認

```bash
./lab.sh ports
```

規約上のポートをいま誰が掴んでいるかを表で出す。ラボがもう起動していて掴んでいるのか、
無関係なプロセスが掴んでいるのかも区別して教える。`.env` で既定値から変えたポートには
`*` が付く。
