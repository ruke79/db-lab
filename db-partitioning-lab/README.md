# パーティショニングの実習

[日本語](README.md) | [English](README.en.md)

PostgreSQL 16 と MySQL 8.0 で **Range / Hash / List** のパーティショニングをそれぞれ作り、
パーティショニングのない baseline のテーブルと、大量のデータでクエリの速さを比べる実習。

> **ポート**: MySQL は 13306、PostgreSQL は 15432 を使う。作業機にすでに入っている
> MySQL（3306）・PostgreSQL（5432）と重ならないようにしたものだ。変えるなら
> `cp .env.example .env` してから直す — 規約は [`../PORTS.md`](../PORTS.md) に。

## 構成

```
db-partitioning-lab/
├── docker-compose.yml
├── postgres/init/          # コンテナの初回起動時に自動で走るスキーマ（baseline / range / hash / list）
├── mysql/init/             # 同じもの（MySQL の文法）
├── scripts/
│   ├── generate_data.py    # 合成した注文データの CSV を作る
│   ├── load_postgres.sh    # CSV -> PostgreSQL の 4 テーブルへ投入
│   ├── load_mysql.sh       # CSV -> MySQL の 4 テーブルへ投入
│   ├── benchmark.py        # クエリ 4 種 × テーブル 4 種の実行時間の比較
│   └── requirements.txt
└── data/                   # 作った CSV が置かれる（コンテナの /data にマウントされる）
```

## 実行の順番

```bash
# 1. DB のコンテナを起動（初回起動で init スクリプトがスキーマを自動で作る）
docker compose up -d
docker compose ps   # healthy になるまで待つ

# 2. データを作る — 飛ばすと 3 が失敗する
#    data/orders_data.csv を作る（既定で 500 万行、1〜2 分）。
#    このディレクトリがコンテナの /data にマウントされている。
python3 scripts/generate_data.py
ROWS=1000000  python3 scripts/generate_data.py    # 軽く
ROWS=20000000 python3 scripts/generate_data.py    # 大きく

# 3. 投入
./scripts/load_postgres.sh
./scripts/load_mysql.sh

# 4. ベンチマーク
pip install -r scripts/requirements.txt --break-system-packages   # ローカルの Python 環境の場合
python3 scripts/benchmark.py
```

`./lab.sh up partitioning` でも起動できる（起動後に次の手順を出す）。

## 知っておくこと二つ（実測から出たもの）

### 1. プルーニングは索引の代わりにならない

`orders_hash` に `customer_id` の索引が抜けていた。2,000 万行で測ったとき:

| クエリ | baseline | range | **hash** | list |
|---|---|---|---|---|
| point_lookup_by_customer | 0.2 ms | 0.3 ms | **52.5 ms** | 0.3 ms |

hash が一番速くあるべきクエリで 200 倍遅かった。原因はパーティショニングではなく索引だ。
`PRIMARY KEY (id, customer_id)` は **先頭の列が `id`** なので `WHERE customer_id = ?` には
使えない。だからプルーニングでパーティション 1 つ（250 万行）まで絞っておいて、
その中を全部なめていた。250 万行の seq scan ≈ 52ms — 数字がきれいに合う。

いまは `idx_hash_customer_id` を足して公平に比べられる。教訓は残る:
**パーティションのプルーニングは「読む範囲」を狭めるだけで、その中をどう探すかは
いまも索引が決める。**

> **すでにコンテナを起動して投入したあとなら**、init スクリプトは初回起動のときだけ走るので
> 索引は自動では作られない。データを入れ直さず、索引だけ足せばよい:
> ```bash
> docker exec -i partlab-postgres psql -U lab -d partlab \
>   -c "CREATE INDEX IF NOT EXISTS idx_hash_customer_id ON orders_hash (customer_id);"
> docker exec -i partlab-mysql mysql -uroot -proot_password partlab \
>   -e "ALTER TABLE orders_hash ADD INDEX idx_hash_customer_id (customer_id);"
> ```

### 2. MySQL の投入は PostgreSQL より遅い（正常）

同じ CSV なのに `load_mysql.sh` が `load_postgres.sh` よりずっと長くかかる。不具合ではない。

- InnoDB は **クラスタ索引**なので、投入がそのまま B+ 木への挿入であり、二次索引 3 つを
  行ごとに更新する。このランダム I/O が支配的だ。
- 二次索引が **バッファプールに入らなければ**、ディスクのランダム I/O に落ちる。
  既定の 512M は 500 万行を想定した値で、2,000 万行では足りない。
- PostgreSQL の `COPY` はヒープに追記していく形なので、同じ仕事をずっと安く済ませる。

さらに、どちらのスクリプトも baseline へ入れたあと range / hash / list へ **3 回複写する**。
つまり実際には 2,000 万行ではなく 8,000 万行の挿入だ。

速くしたいなら:

```bash
# バッファプールを上げてコンテナを作り直す（データはボリュームに残る）
cp .env.example .env
sed -i 's/^PARTLAB_MYSQL_BUFFER_POOL=.*/PARTLAB_MYSQL_BUFFER_POOL=4G/' .env
docker compose up -d
```

`load_mysql.sh` はすでに `sql_log_bin=0`・`unique_checks=0`・`foreign_key_checks=0` を
セッションに掛けて、メモリを増やさずに削れる費用から減らしている。

パーティショニングの効きだけを見るのが目的なら **500 万行でも足りる。**
（`ROWS=5000000 python3 scripts/generate_data.py`）

## 何を比べることになるのか

| クエリ | 有利なパーティショニング | 理由 |
|---|---|---|
| ある月の range 照会 | Range | その月のパーティション 1 つだけを走査（partition pruning） |
| customer_id の単件照会 | Hash | データが 8 つのパーティションに均等に散る → 各パーティションが小さくなる |
| region での絞り込み | List | その region のパーティション 1 つだけを走査 |
| GROUP BY の全件集計 | なし（どれも不利） | 全パーティションをなめるので、パーティショニングの利点がほとんどない |

PostgreSQL では `EXPLAIN (ANALYZE, BUFFERS) SELECT ...` を自分で実行すると、
`Partitions removed` と実際に走査したパーティションの数を目で確かめられる。
MySQL は `EXPLAIN SELECT ...` の `Extra` 列、または `EXPLAIN PARTITIONS SELECT ...`
（8.0 では EXPLAIN に partitions 列が含まれる）で確かめられる。

## 大事な違い: PostgreSQL と MySQL の「受け付けない値」の扱い

- **PostgreSQL**: `PARTITION ... DEFAULT` で、一覧にない値も受けるパーティションを作れる。
  この実習の `orders_list_other` がその役目だ。
- **MySQL**: LIST パーティショニングに default / catch-all のパーティションという概念がない。
  一覧にない値を INSERT すると **エラー**になる。

この違いを自分で確かめるなら:

```bash
INCLUDE_UNKNOWN_REGION=1 python3 scripts/generate_data.py
./scripts/load_postgres.sh   # 成功（orders_list_other に入る）
./scripts/load_mysql.sh      # orders_list の投入の段でエラー（意図した動き）
```

## 次の段

この環境は [`../sharding-lab/`](../sharding-lab/README.md) でそのまま再利用する。
同じ `orders` ドメインを使っているので、**同じ表を分ける（パーティショニング）**ことと
**別のインスタンスに分ける（シャーディング）**ことの差がそこで見える。

- Range パーティションの表 → シャーディングの「Range を基準にしたシャードキー」の設計と比べる
- Hash パーティションの表 → シャーディングの「Consistent Hashing」と比べる基準点
- List パーティションの表 → region を基準にしたシャーディングの設計の下敷き
