# Citus の実習 — 分散 PostgreSQL

[日本語](README.md) | [English](README.en.md)

Citus は PostgreSQL の拡張（extension）だ。アプリがルーティングしていた
[`../sharding-lab/`](../sharding-lab/README.md) と違って、**データベース自体が分散する**。
アプリはただ Postgres に SQL を投げる。

三つのやり方の比較と、この実習の結論は [`COMPARISON.md`](./COMPARISON.md) に。

> **ポート**: コーディネータだけがホストに 15440 で開く。ワーカ 3 台はコンテナの
> ネットワーク内にしかないので衝突の対象にならない。変えるなら `cp .env.example .env`
> してから直す — 規約は [`../PORTS.md`](../PORTS.md) に。

## 何が変わるのか

手で書いた実装では **表現すらできなかった** ことが、ここでは当たり前になる。

- **交差シャードの結合**: customers ⋈ orders ⋈ order_items ⋈ products の 4 重結合
- **分散トランザクション**: 複数のワーカにまたがる原子的な書き込み（2PC）
- **無停止のリシャーディング**: `rebalance_table_shards()` という関数一つ

引き換えに Postgres に縛られ、分散キーの設計と HA は依然として残る。

## 構成

```
citus-lab/
├── docker-compose.yml          # コーディネータ + ワーカ 3 台
├── init/01-citus-extension.sql # CREATE EXTENSION citus
├── sql/
│   ├── 01-schema.sql           # 分散 / 参照テーブル（co-location が核心）
│   ├── 02-seed.sql             # 合成データ
│   ├── 03-cross-shard-queries.sql   # 交差シャードのクエリのデモ
│   └── 04-distributed-transactions.sql
├── scripts/
│   ├── 01-register-workers.sh  # ワーカの登録
│   ├── 02-setup-tables.sh      # スキーマ + データ
│   ├── 03-query-demos.sh       # EXPLAIN で実行計画を見る
│   ├── 04-failure-demo.sh      # ワーカの障害
│   ├── 05-rebalance-demo.sh    # リバランス
│   └── verify.sh               # 実クラスタでの検証 5 項目（下の「検証の水準」）
└── COMPARISON.md               # 三つのやり方の比較と結論
```

## 実行

```bash
docker compose up -d
./scripts/01-register-workers.sh
./scripts/02-setup-tables.sh
./scripts/03-query-demos.sh      # ここが見どころ
```

`./lab.sh up citus` でも起動できる（起動後に次の手順を出す）。

## 三つのテーブル型

| 型 | 関数 | 使いどころ |
|---|---|---|
| 分散 | `create_distributed_table` | customer_id でシャーディングされる大きなテーブル |
| 分散 + co-located | `colocate_with =>` | 同じ顧客のデータを同じワーカに集めてローカルで結合する |
| 参照 | `create_reference_table` | 小さくてよく結合されるテーブルを全ワーカに複製する |

`03-query-demos.sh` の EXPLAIN で `Task Count` を見ると、こうなるはずだ。

- 単一顧客の 4 重結合 → 1（co-location の効き）
- 全件の集計 → 32（すべてのシャードを並列）

実際にそうなっているかを断定するのが `scripts/verify.sh` だ（C1〜C5）。

## 版について

- Citus 14.0（PostgreSQL 18）が最新。この実習は安定を取って 13.0（PG17）を既定にしている。
- いまもオープンソース（Microsoft、一部に Apache ライセンス）。
- イメージ: `citusdata/citus:13.0`

Citus の関数名は版によって変わる（`master_add_node` → `citus_add_node` など）。
ここでは 13.0 時点の新しい名前を使っている。14.0（PG18）に上げるにはイメージの
タグを変えるだけでよいが、関数のシグネチャが変わっていないかリリースノートを
確かめるのが安全だ。

## 検証の水準（正直な告知）

**実際に確かめたもの**

- SQL のスキーマ（括弧の対応、Citus の PK の要件 — 分散キーが PK に含まれること）
- 名前付きクエリの抜き出し（5 つのクエリが正しく分かれること）
- すべてのシェルスクリプトの文法

**確かめていないもの**

- Citus クラスタの実際の起動、ワーカの登録、分散テーブルの作成
- 交差シャードのクエリの実際の実行計画（`Task Count` など）
- 2PC の分散トランザクションの動き

これらを自分の機械で断定するために `scripts/verify.sh` を置いてある。
クラスタを起動したあとに走らせると、ワーカ 3 台・co-location が単一グループ・
`Task Count` が 1 対 N・参照テーブルが全ワーカに配置・ワーカをまたぐロールバックの
原子性、の 5 項目を PASS / FAIL で出す。
