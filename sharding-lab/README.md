# シャーディングの実習 — 三つの言語の実装

`customer_id` を一貫性ハッシュで 4 つの独立した MySQL インスタンスへルーティングする
アプリケーションレベルのシャーディングを、**Spring Boot / Python（FastAPI） /
Node.js（Express）** の三つで実装したもの。

シャードキーを選んだ根拠は [`SHARD_KEY_DESIGN.md`](./SHARD_KEY_DESIGN.md) に。

> **ポート**: shard0〜shard4 が 13307〜13311 を使う。docker で起動しても
> `setup_multi_instance_mysql.sh` で起動しても同じポートなので、`config/shards.yml` を
> そのまま使える（multi-instance はパスワードだけが空なので `SHARD_PASSWORD=` を付ける）。
> 変えるなら `cp .env.example .env` してから直す — 規約は [`../PORTS.md`](../PORTS.md) に。
> アプリは `.env` を自動では読まないので、`set -a; . ./.env; set +a` で入れて実行する。

## 補強の文書

- [`MULTI_HOST.md`](./MULTI_HOST.md) — 複数インスタンス・物理 2 台での検証（リシャーディングの実測）
- [`GLOBAL_SECONDARY_INDEX.md`](./GLOBAL_SECONDARY_INDEX.md) — シャードキー以外での参照（order_id → 注文）
- [`EXPAND_CONTRACT.md`](./EXPAND_CONTRACT.md) — 無停止スキーママイグレーションの 5 段の状態機械（テスト 20 件）
- [`CONSISTENT_BACKUP.md`](./CONSISTENT_BACKUP.md) — グローバルに一貫したバックアップ（フェンス + 同時スナップショット）の設計と検証
- [`HARDENING.md`](./HARDENING.md) — ルータのスナップショット、GSI × リシャーディング、テスト、検証のランナー、観測性・バックアップ・プール・スキーマ
- [`INTERVIEW_QA.md`](./INTERVIEW_QA.md) — この実習に基づくシニア面接の Q&A 16 問
- `./run_tests.sh` — テスト全体（Python 42 件 + Node 11 件を実行して確認）

## 構成

```
sharding-lab/
├── SHARD_KEY_DESIGN.md          # シャードキーの設計の文書
├── docker-compose-shards.yml    # 独立した MySQL 4 台（shard0〜shard3）
├── mysql-shards/init/           # 各シャードに共通のスキーマ
├── config/shards.yml            # Python / Node / コーディネータが共有するシャードの設定
│                                #   （ポートと資格情報は .env で上書きする — ../PORTS.md）
├── config/migration_state.json  # リシャーディングの状態（コーディネータが更新、アプリがポーリング）
├── spring-app/                  # Spring Boot  （ポート 8080）
├── python-app/                  # FastAPI      （ポート 8081）
├── node-app/                    # Express      （ポート 8082）
├── resharding/                  # リシャーディングのコーディネータの CLI（repair を含む）
├── chaos/inject.sh              # 障害の注入（kill / freeze / partition）
├── tests/run_scenarios.sh       # 障害のシナリオの自動検証
└── scripts/
    ├── verify_routing_parity.sh # DB なしで三つのリングのロジックの一致を検証する
    ├── compare_apps.sh          # 動いている三つのアプリの実行時の比較
    ├── test_distribution.sh     # 大量に作ってから分散を確かめる
    ├── seed_shards.py           # 大量のテストデータの投入
    ├── run_resharding_demo.sh   # リシャーディングの全過程を段ごとに実行する
    └── traffic.sh               # リシャーディング中の無停止の検証（write-then-read）
```

三つのアプリはポートが違うので、**同時に起動しておいて** 同じ `customer_id` が
三つのアプリすべてで同じシャードへ行くかを直に比べられる。

## 三つの実装は同じように動くのか

この実習でもっとも大事なところなので、実際に検証した。

```bash
./scripts/verify_routing_parity.sh 20000
```

20,000 個のキーについて、Java / Python / Node の三つのリングのルーティングの結果が
**すべて一致** することを確かめた（wrap-around の経路 69 件を含み、シャードを足した
あとの再配置の結果まで一致する）。

一致させるために各言語で処理しなければならなかった落とし穴は次のとおり。

| 言語 | 落とし穴 | 解決 |
|---|---|---|
| Java（基準） | MD5 の先頭 8 バイトを signed long として読むので **半分が負** になる | — |
| Python | `int` が任意精度なので常に正 → リングの並び順が変わる | 2^63 以上なら 2^64 を引いて signed を再現する |
| Node | `Number` は 53 ビットまでしか正確でない → 下位のビットが **静かに** 失われる | `BigInt.asIntN(64, ...)` を使う |

三つの言語いずれも `TreeMap.ceilingEntry` の意味（= h 以上である最初の要素、無ければ
wrap-around）を、それぞれの流儀で再現しなければならないという点も同じだ。

## 実行

```bash
# 1. シャード 4 台の起動
docker compose -f docker-compose-shards.yml up -d

# 2. 三つのアプリをそれぞれ別のターミナルで
cd spring-app && mvn spring-boot:run                        # :8080
cd python-app && pip install -r requirements.txt && uvicorn app.main:app --port 8081
cd node-app   && npm install && npm start                   # :8082

# 3. 実行時の比較
./scripts/compare_apps.sh 50
```

## 実装ごとの設計の違い

ルーティングの **結果** は同じだが、ルーティングを **実装する方式** は言語ごとに違う。

- **Spring**: `AbstractRoutingDataSource` + `ThreadLocal(ShardContext)`。
  一つの `DataSource` のように見えて、クエリを実行する時点で実際の対象の DB が決まる。
  既存の JDBC のコードをほとんど変えずに済むのが長所だ。
- **Python / Node**: シャードの id でコネクションプールを明示的に選ぶ。
  async の環境では ThreadLocal の類はコンテキストが混ざり、**見当違いのシャードへ
  書き込みが起きる** 危険があるので、意図して避けた。そのかわりルーティングが
  コードに表れていてデバッグしやすい。

## 先に確かめたリシャーディングの効果

シャードを 4 個から 5 個へ増やしたときに動かさなければならないデータの割合
（20,000 個のキーを基準に）。

| 方式 | 移動量 |
|---|---|
| 静的なモジュロ（`% 4` → `% 5`） | **80.00%** |
| 一貫性ハッシュ（vnode 150） | **19.89%**（理論値 1/5 = 20%） |

これを実際の DB のデータで移しながら、無停止のリシャーディングが可能かまでを
次の段で扱う。

## 無停止リシャーディング

シャード 4 個 → 5 個の増設を、サービスを止めずに行う。
手順と設計の根拠は [`RESHARDING_PLAYBOOK.md`](./RESHARDING_PLAYBOOK.md) に。

```bash
docker compose -f docker-compose-shard4.yml up -d
python3 scripts/seed_shards.py
./scripts/run_resharding_demo.sh        # 段ごとに止まりながら進む
./scripts/traffic.sh 300                 # （別のターミナルで）無停止の確認
```

中心にある考えは **書き込みを先に両方へ送り、読み取りをあとから渡す** ことだ。

| 状態 | 読み取り | 書き込み | ロールバック |
|---|---|---|---|
| `STEADY` | v1 | v1 | — |
| `DUAL_WRITE` | v1 | v1 + v2 | 可 |
| `VERIFIED` | v1 | v1 + v2 | 可 |
| `CUTOVER` | **v2** | v1 + v2 | **可** |
| `COMPLETED` | v2 | v2 | 不可 |

`CUTOVER` でも v1 へ書き続けるので、問題が起きたら状態を戻すだけでよい。
データの復旧作業が要らないことがこの設計の核心だ。

## 障害の予防 / 発生 / 回復

シャーディングの本当の価値である **障害の隔離** を実際に検証する。
シナリオの一覧と設計の根拠は [`FAILURE_SCENARIOS.md`](./FAILURE_SCENARIOS.md) に。

```bash
./scripts/apply_repair_log_schema.sh   # 復旧ログのテーブルの適用（最初の 1 回だけ）
./tests/run_scenarios.sh               # シナリオの自動検証（期待する挙動を断言する）
./chaos/inject.sh kill shard2          # 手での障害の注入
./chaos/inject.sh restore shard2
```

| 区分 | 項目 |
|---|---|
| 予防 | コネクションのタイムアウト、シャードごとのサーキットブレーカ、部分的な障害のヘルスチェック、dual-write の復旧ログ |
| 発生 | シャードの停止（`kill`）/ 止まり（`freeze`）/ ネットワークの分離（`partition`） |
| 回復 | サーキットの自動の閉じ、復旧ログの再生（`repair`）、リシャーディングのロールバック |

要は **ブレーカがシャードごとに独立している** ことだ。一つを共有すれば、
シャード 1 個の障害で全体が遮断される。`freeze` が `kill` より危険な理由
（TCP は繋がるのに応答が無く、タイムアウトまで待つ）もここで確かめる。
