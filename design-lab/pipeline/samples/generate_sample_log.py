#!/usr/bin/env python3
"""
dry-run 用の合成 Postgres ログ生成器。

実際の Mastodon スキーマ（公開ドキュメントに基づく: accounts, statuses, follows,
favourites, mentions, notifications）によくあるクエリパターンを真似て作る。
run_pipeline.sh --dry-run がこのファイルを使う。

注意: これはデモ用の合成データである。実際のインスタンスの本当の分布とは
異なりうる。本当の評価には setup_mastodon.sh で実インスタンスを立て、ログを取る必要がある。
"""
import random
from pathlib import Path

random.seed(7)
lines = []


def log(stmt, params=None):
    lines.append(f'2026-07-26 10:15:23.{random.randint(100,999)} UTC [1234] LOG:  execute <unnamed>: {stmt}')
    if params:
        ps = ", ".join(f"${i+1} = '{v}'" for i, v in enumerate(params))
        lines.append(f'2026-07-26 10:15:23.{random.randint(100,999)} UTC [1234] DETAIL:  parameters: {ps}')


for _ in range(3000):
    aid = random.randint(1, 50000)
    r = random.random()
    if r < 0.40:
        log('SELECT "statuses".* FROM "statuses" WHERE "statuses"."account_id" = $1 '
            'ORDER BY "statuses"."id" DESC LIMIT $2', [aid, 20])
    elif r < 0.55:
        log('SELECT "accounts".* FROM "accounts" WHERE "accounts"."id" = $1 LIMIT $2', [aid, 1])
    elif r < 0.70:
        sid = random.randint(1, 300000)
        log('SELECT "statuses".* FROM "statuses" WHERE "statuses"."id" = $1 LIMIT $2', [sid, 1])
    elif r < 0.80:
        log('INSERT INTO "statuses" ("account_id", "text", "created_at") VALUES ($1, $2, $3) '
            'RETURNING "id"', [aid, "hello world", "2026-07-26"])
    elif r < 0.90:
        target = random.randint(1, 50000)
        log('SELECT "follows".* FROM "follows" WHERE "follows"."account_id" = $1 '
            'AND "follows"."target_account_id" = $2 LIMIT $3', [aid, target, 1])
    elif r < 0.97:
        log('SELECT "notifications".* FROM "notifications" WHERE "notifications"."account_id" = $1 '
            'ORDER BY "notifications"."id" DESC LIMIT $2', [aid, 15])
    else:
        sid = random.randint(1, 300000)
        log('SELECT "mentions".* FROM "mentions" WHERE "mentions"."status_id" = $1', [sid])

out = Path(__file__).parent / "mastodon_pg.log"
out.write_text("\n".join(lines) + "\n")
print(f"[sample] wrote {out} ({len(lines)} lines, {len([l for l in lines if 'LOG:' in l])} statements)")
