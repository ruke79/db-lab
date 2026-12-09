# サービス評価パイプライン

[日本語](README.md) | [English](README.en.md)

実際の Postgres クエリログを、`analyze_shard_key.py` が読める形式に変換するツール。

```
Mastodon（または他のサービス） → Postgres クエリログ → extract_pg_queries.py
                                                            ↓ JSONL
                                                  analyze_shard_key.py → 判定
```

## 手早く試す（Docker なし）

```bash
python3 samples/generate_sample_log.py    # 合成ログを生成（すでに生成済み）
./run_pipeline.sh --dry-run --table statuses --keys account_id,id --shards 8
```

`account_id` が推奨され、`id` が失格になることをその場で確認できる。

## 実際の Mastodon で動かす（Docker が必要）

```bash
./setup_mastodon.sh              # 公式リポジトリの clone・起動・クエリログ有効化
./generate_traffic.sh 30 30      # API で実トラフィックを発生（30 アカウント x 30 アクティビティ）
./run_pipeline.sh --table statuses --keys account_id,id --shards 8
```

## 他のサービスに適用するには

`extract_pg_queries.py` は Mastodon 専用ではない。Postgres が `log_statement='all'` で出力する
**任意の Rails / 一般的なアプリケーション**のログを解析できる。

```bash
python3 extract_pg_queries.py --log <任意の postgres ログ> --out out.jsonl --table <テーブル名>
python3 ../scripts/analyze_shard_key.py --log out.jsonl --keys <候補1,候補2> --shards 8
```

GitLab のようにローカル起動が重いサービスは、公開されているスキーマを読んでワークシートの
1 段階（候補の洗い出し）だけを行い、2 段階（定量評価）は飛ばすか、自前のステージング環境の
ログで代替する。

## パーサーがしていること（`extract_pg_queries.py`）

Rails などが prepared statement として出力する 2 行を 1 つに結合し、値を埋め戻す。

```
LOG:  execute <unnamed>: SELECT "statuses".* FROM "statuses"
      WHERE "statuses"."account_id" = $1 ORDER BY "statuses"."id" DESC LIMIT $2
DETAIL:  parameters: $1 = '542', $2 = '20'
```

↓

```json
{"op": "statuses.select", "filters": {"account_id": "542"}, "weight": 1}
```

**限界**: 正規表現ベースの近似パーサーである。単純な WHERE（カラム = 値 を AND でつないだもの）
だけが正確で、サブクエリ・複雑な OR・JOIN の ON 句は無視する。目的は完全な SQL 解析ではなく、
シャードキーの候補を素早く絞り込むことにある。

## 検証レベル

**実行検証済み**: 合成 Postgres ログ（Mastodon の実スキーマに基づく 3,000 ステートメント）で、
パイプライン全体（解析 → テーブル絞り込み → 評価）を end-to-end で確認。パラメータの埋め戻し、
WHERE 句の抽出、INSERT のカラム抽出がいずれも正確であることを確認し、`account_id` の推奨と
`id` の失格まで再現した。

**未検証**: 実際の Mastodon の Docker 起動、`generate_traffic.sh` の API 呼び出し、本物の本番ログの
解析（Docker とネットワークのある実行環境がなく、スクリプトのロジックのみを確認している）。
