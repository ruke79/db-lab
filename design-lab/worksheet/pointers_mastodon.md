# 調査ポインタ: Mastodon

[日本語](pointers_mastodon.md) | [English](pointers_mastodon.en.md)

読むべき順に並べてある。ワークシートを埋める前に、最低でも 1〜3 番は読む。

## 1. 公式スケーリング文書（まずここから）

https://docs.joinmastodon.org/admin/scaling/

- 公式の立場は、書き込み経路は Postgres の垂直スケール以外に答えがなく、
  **読み取り経路だけ** hot read replica で広げる、というもの。
- コネクション数の計算式が載っている（Web ワーカー + バックグラウンドワーカー +
  ストリーミングサービス、それぞれのプールサイズの合計）。
- pgBouncer へ切り替える時期（接続 200 本あたり）が明記されている。

**ワークシートの 0 段階に書くこと**: 「すでにどの緩和策を使っているか」に pgBouncer と
リードレプリカを記入する。

## 2. アーキテクチャ概要

https://softwaremill.com/the-architecture-of-mastodon/

- Rails のモノリス。Postgres が唯一の信頼できる情報源（source of truth）で、
  Redis はキャッシュと Sidekiq のキュー。
- **注意**: この著者も「Sidekiq のジョブは読み書きの両方を master で行う」と指摘している。
  つまりリードレプリカによる拡張には限界があるということ。

## 3. 大規模運用の実例（25TB 超）

https://www.socallinuxexpo.org/scale/20x/presentations/how-tame-mastodon-lessons-postgresql-scale/

- 匿名の大規模インスタンスの事例: 25TB 超、レプリカ 15 台、WAL が毎時 150GB、
  プライマリ単独で毎時 2.3 億件超のトランザクション。
- 「Big Table 問題」: 巨大な単一テーブルにカラム・制約・インデックスを追加する難しさ。
  シャーディングを論じる前に、すでにどんな痛みが出るのかを示している。

## 4. スキーマの確認（実際のテーブルとカラム）

https://github.com/mastodon/mastodon/blob/main/db/schema.rb

主要なテーブルとカラム（ワークシート 1 段階の候補洗い出しにそのまま使う）:

| テーブル | 主要カラム | 備考 |
|---|---|---|
| `accounts` | `id` | ローカルとリモートのアカウントすべて |
| `statuses` | `id`, `account_id`, `in_reply_to_account_id` | 最も成長するテーブル |
| `follows` | `account_id`, `target_account_id` | 双方向の関係 |
| `favourites` | `account_id`, `status_id` | |
| `mentions` | `account_id`, `status_id` | |
| `notifications` | `account_id`, `activity_id` | 自アカウントの通知箱 |

## 5. ディスクとインデックスの問題（運用上の痛点）

https://blog.thms.uk/2024/01/pg-repack-mastodon/

- `statuses` テーブルに dead row が溜まり、pg_repack で整理した話。
- なぜ重要か: **VACUUM の問題が、Notion と同じくここでも繰り返されるパターンなのかを確認すること。**

---

## このサービスでパイプラインを回す

```bash
cd pipeline
./setup_mastodon.sh          # ローカルインスタンスとクエリログ
./generate_traffic.sh 30 30  # アカウント 30 個、各 30 アクティビティ
./run_pipeline.sh --table statuses --keys account_id,id --shards 8
```

## ワークシートを埋めるときに考えてみる問い

- 公式文書が「書き込みは垂直スケールのみ」と言い切る理由は何だろうか。
  （単一インスタンスの運営者が圧倒的に多いことと関係があるだろうか）
- `statuses` の中で `account_id`（自分の投稿一覧）と `id`（単件取得、たとえば返信スレッド）が
  競合しているが、実際のトラフィックではどちらが優勢だろうか。
- 連合（federation）という構造 — 他サーバーのアカウントや投稿もローカル DB にキャッシュされる —
  はシャードキーの選択にどう影響するだろうか。（リモートアカウントも `accounts.id` を持つ）
