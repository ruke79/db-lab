# シャードキー設計ラボ

[日本語](README.md) | [English](README.en.md)

新しいプロジェクトでシャードキーを決めるときに使うガイドと評価ツール。

## 構成

```
design-lab/
├── SHARD_KEY_PLAYBOOK.md          # ★ 本体: 0〜6 段階の意思決定ガイド
├── scripts/analyze_shard_key.py   # 候補キーの定量評価（Figma の shadow readiness に相当）
└── samples/ecommerce_workload.jsonl  # サンプルワークロード 20,000 件
```

## クイックスタート

```bash
python3 scripts/analyze_shard_key.py \
  --log samples/ecommerce_workload.jsonl \
  --keys customer_id,order_id,seller_id,region --shards 8
```

出力例:

```
candidate           single-shard%   data skew   load skew   distinct
customer_id                 85.0%       1.03x       1.11x     12,676   <- recommended
order_id                    10.1%       1.07x       1.08x      2,022   x  access pattern mismatch
seller_id                   27.5%       1.07x       3.02x      2,123   x  hotspot
region                      82.8%       4.00x       3.98x          4   x  low cardinality
```

## 実際のクエリログで使うには

JSONL の 1 行に 1 クエリ:

```json
{"op": "list_orders", "filters": {"customer_id": 123, "region": "JP"}, "weight": 1}
```

- `filters`: そのクエリの WHERE 条件に現れるカラムと値
- `weight`: 実行頻度（省略時は 1）

抽出元: スロークエリログ、APM トレース（Datadog / New Relic）、アプリケーションレベルのクエリログ。

## このツールが捕まえる三つの罠

1. **分布が均一でも良いキーとは限らない** — `order_id` は分布 1.07x と完璧だが、
   クエリがそのキーで絞り込まないため単一シャード率が 10% しかない
2. **データ分布 ≠ 負荷分布** — `seller_id` はデータは均一なのに、巨大販売者のせいで
   負荷の偏りが 3.02x になる
3. **単一の指標で一位を選んではいけない** — `region` は単一シャード 82.8% で二位だが、
   ユニークキーが 4 個しかないため失格

## 実サービスでの評価演習

プレイブックを実際のオープンソースサービスに適用してみるワークシートとパイプライン。

```
worksheet/
├── EVALUATION_WORKSHEET.md   # ★ 汎用の記入フォーム（0〜6 段階）
├── pointers_mastodon.md      # Mastodon 調査の順序とスキーマ要約
└── pointers_gitlab.md        # GitLab 調査の順序（実際の決定と照合できる）

pipeline/
├── extract_pg_queries.py     # Postgres クエリログ -> JSONL（中核ロジック）
├── setup_mastodon.sh         # Mastodon のローカル起動とクエリログ有効化
├── generate_traffic.sh       # API で実トラフィックを発生させる
└── run_pipeline.sh           # 全体のオーケストレーション（--dry-run 対応）
```

対象として勧めるのは次の二つ。性格が正反対なので、両方やると対比になる:

- **Mastodon** — ローカルに立てて実測できる。「シャーディングなしで耐えている」事例
- **GitLab** — 実在の「database sharding チーム」の決定が公開されている。評価したあとで答え合わせができる

手早く試すなら: `cd pipeline && ./run_pipeline.sh --dry-run`

## 検証レベル

**実行検証済み**: 20,000 件のサンプルで四つの候補を評価し、三つの罠を再現、失格判定ロジックまで確認。

**未検証**: 実際の本番クエリログでの動作（ログ形式はプロジェクトごとに異なるため）。
