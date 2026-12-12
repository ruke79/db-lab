# db-lab — シャーディングと大規模データの実習

[日本語](README.md) | [English](README.en.md)

ローカルの機械だけで、一つの表を分けるところから始めて、**アプリケーションレベルの
シャーディング**を三つの言語で実装し、無停止でリシャーディングし、規模を上げて
壊してみるための実習をまとめたもの。
読み物ではなく、`docker compose up` から始まって自分で数値を取るところまでが入っている。

```bash
./lab.sh doctor          # この機械で何ができるかの診断（道具・資源・ポート）
./lab.sh list            # ラボの一覧
./lab.sh up partitioning # 起動（起動後に「次にやること」も出る）
```

## 五つのラボ

| ラボ | 何をするか | コンテナ |
|---|---|---|
| [`design-lab/`](./design-lab/README.md) | シャードキーを決める 0〜6 段階のプレイブックと、候補キーを定量評価するツール。実アプリ（Mastodon）からクエリログを取って評価にかけるパイプラインまで | 不要 |
| [`db-partitioning-lab/`](./db-partitioning-lab/README.md) | PostgreSQL 16 と MySQL 8.0 で **Range / Hash / List** のパーティショニングを作り、パーティショニングのない表と速さを比べる。「プルーニングは索引の代わりにならない」が数字で出てくる | MySQL + PostgreSQL |
| [`sharding-lab/`](./sharding-lab/README.md) | `customer_id` を一貫性ハッシュで 4 つの独立した MySQL へ振り分けるシャーディングを **Spring Boot / FastAPI / Express** の三つで実装。無停止リシャーディング・グローバル二次索引・無停止スキーマ移行・一貫したバックアップ・障害注入（テスト 53 件） | MySQL 4〜5 台 |
| [`citus-lab/`](./citus-lab/README.md) | 分散 PostgreSQL（Citus）。アプリではなく **DB 自体が分散**するとき、手で書いた実装では表現すらできなかった交差シャードの結合と分散トランザクションが当たり前になる — そして何に縛られるか | コーディネータ + ワーカ 3 台 |
| [`scale-lab/`](./scale-lab/README.md) | 合否のない計測。行数を 10 倍にしたとき運用操作の時間がどう伸びるか（定数 / 線形 / 超線形）、サーバパラメータの A/B、loop デバイスでのディスク障害注入 | MySQL + PostgreSQL |

順番に意味がある。**db-partitioning-lab で「表を分ける」を見てから → design-lab でキーを選び
→ sharding-lab で「インスタンスを分ける」を実装して壊し → citus-lab で「DB にやらせる」と
比べ → scale-lab で規模を上げる**。
どこから読んでも困らないようにはしてあるが、パーティショニングとシャーディングの差が
まだはっきりしないなら db-partitioning-lab から、シャードキーの決め方を探しているなら
design-lab の `SHARD_KEY_PLAYBOOK.md` から読むのが早い。

## はじめに

```bash
git clone https://github.com/ruke79/db-lab
cd db-lab
./lab.sh doctor
```

`doctor` が足りない道具（docker・python3・node・mvn・dmsetup …）とポートの衝突を
まとめて出す。必要なのは docker と python3 だけで、残りは使うラボによる。

ポートは標準番号を避けて 13000〜15999 に寄せてある
（作業機にすでに入っている MySQL 3306 / PostgreSQL 5432 とぶつからないため）。
規約と変え方は [`PORTS.md`](./PORTS.md) に。

## 何が得られて、何が得られないか

得られるもの — 本物の GTID レプリケーション遅延、本物のサーキットブレーカの
タイミング、本物の大規模 `ALTER` のロック時間、本物の InnoDB クラッシュ復旧、
二重書きの最中に流し続けたトラフィックの成否。

得られないもの — 大陸間の実際のインターネットのジッタ、数万 QPS の同時実行、
クラウドの IOPS スロットリング、数か月の媒体の劣化。

だから計測の結果には「本番でも通る」という札は付けない。
**「ローカルでこの程度の信頼度で検証した」** として残す。scale-lab の数値は
ハードウェアに依存するので、絶対値ではなく同じ条件どうしの比として読む。

## 文書の言語

各ラボの文書は日本語（`*.md`）と英語（`*.en.md`）の二つを置いている。
コードの中のコメントは日本語。

## ライセンス

MIT License — [`LICENSE`](./LICENSE) を参照。
