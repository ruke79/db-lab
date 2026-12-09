# 大規模データ・ハードウェア障害・チューニングのラボ

[日本語](README.md) | [English](README.en.md)

正しさのテスト（sharding-lab/run_tests.sh）とは **系統の違う** 計測道具をまとめたもの。
合否がなく、ハードウェアに依存するので、数値は「この機械での相対比較」としてしか使わない。

## 構成

すべてのスクリプトは `--db mysql|pg` で対象を選ぶ（既定は mysql）。エンジンごとの接続・
コンテナ・ポートは `scripts/scalelab_db.py` の一か所にまとめてある。

```
scale-lab/scripts/
├── generate_scale_data.py   # バルクロード（パイプライン化、あとから増やせる）
├── measure_at_scale.py      # 大規模での運用操作の時間 + ALTER 中の書き込み待ちの実測
├── compare_scales.py        # 規模ごとの増加曲線（定数 / 線形 / 超線形の判定）
├── inject_hw_failure.sh     # ハードウェア障害の注入（安全装置を何重にも）
├── hw_probe.py              # 障害中の書き込み結果を、サーキットブレーカ経由で 1 秒ごとに記録
├── tuning_ab.py             # サーバパラメータの A/B（計測衛生を守る）
└── scalelab_db.py           # MySQL / PG 共通の接続層
docker-compose.yml           # 計測用 scalelab-mysql(:13320) / scalelab-pg(:15420)
                             # 障害注入用 scalelab-hw-mysql(:13321) / scalelab-hw-pg(:15421) — profile hw
```

> 2026-12-09 より前の README は上のスクリプト群を紹介していたが、実際にリポジトリに
> あったのは `tuning_ab.py` だけだった。残りはこの日に新しく書いた。

## 大規模データ（generate / measure / compare）

```bash
docker compose up -d scalelab-mysql
python3 scripts/generate_scale_data.py --rows 10000000      # 1,000 万
python3 scripts/measure_at_scale.py --include-alter --include-backup
python3 scripts/generate_scale_data.py --rows 100000000     # 同じテーブルを 1 億まで増やす
python3 scripts/measure_at_scale.py --include-alter --include-backup
python3 scripts/compare_scales.py
```

`measure_at_scale.py` は COUNT / 主キー検索 / ALTER 4 種 / mysqldump の時間を計り、ALTER の
あいだ別のコネクションから INSERT を続けて、**書き込み 1 件が最大で何秒ふさがれたか** を
いっしょに記録する。`compare_scales.py` は二つの規模のあいだの増加指数
k = log(t2/t1)/log(n2/n1) から、定数 / 準線形 / 線形 / 超線形を判定する。結果は
`results/scale-<行数>-<時刻>.json`。

### 実測（2026-12-09、測定機: 24 コア / 125GB RAM / NVMe、MySQL 8.0.46、バッファプール 8GiB）

同じ `orders_big` テーブルを 1,000 万 → 1 億行に増やして二回測った。ALTER は規模ごとに 1 回の測定。

| 操作 | 1,000 万行 | 1 億行 | 指数 k | 判定 | ALTER 中の書き込み最大待ち（1,000 万 → 1 億） |
|---|---|---|---|---|---|
| テーブルサイズ | 1.04 GiB | 10.43 GiB | 1.00 | 線形 | |
| 主キー 1 件の検索 | 0.24 ms | 0.42 ms | 0.24 | 定数 | |
| `COUNT(*)` | 0.12 s | 3.92 s | 1.53 | 超線形 | |
| ADD COLUMN `INSTANT` | 0.57 s | 2.52 s | — | （下の注を参照） | 0.53 s → 2.52 s |
| ADD INDEX `INPLACE, LOCK=NONE` | 36.9 s | 355 s（5.9 分） | 0.98 | 線形 | 5 ms → 39 ms |
| テーブル再構築 `INPLACE, LOCK=NONE` | 180 s | 1,114 s（18.6 分） | 0.79 | 準線形 | 33 ms → 145 ms |
| テーブル再構築 `COPY` | 23.8 s | 671 s（11.2 分） | 1.45 | 超線形 | **23.7 s → 671 s** |
| mysqldump（論理バックアップ） | 8.0 s | 82 s | 1.01 | 線形 | |

ロード: 9,000 万行の追加に 552 秒（16.3 万行/s）。1,000 万行までは 31.5 万行/s だった —
テーブルがバッファプールより大きくなるにつれて遅くなった。

読み方

- **`COPY` は速いが、そのあいだ書き込みが全部止まる。** 1 億行では INSERT 1 件が 671 秒
  待った = サービスの書き込みが 11 分停止。`INPLACE, LOCK=NONE` は 1.7 倍の時間がかかるが、
  書き込みの待ちは最大 0.145 秒だった。大きなテーブルのスキーマ変更では「どれだけかかるか」
  より先に「そのあいだ書き込めるか」を問うべき理由である（gh-ost や pt-osc が存在する理由）。
- **超線形はバッファプールの境界で出る。** 1,000 万行（1GiB）は 8GiB のバッファプールに
  収まり、1 億行（10.4GiB）は収まらない。`COUNT(*)` と `COPY` が 10 倍のデータに
  34 倍・28 倍かかったのは、アルゴリズムではなくメモリからディスクへの切り替わりのせいである。
  規模の実験で「10 倍なら 10 倍」と仮定してはいけない地点。
- **INSTANT ADD COLUMN それ自体は定数である。** 測定の直後、同じ 1 億行でもう一度計ると
  0.07 秒（docker exec のオーバーヘッドを含む）で、繰り返し再現する。上の表の 0.57s / 2.52s は
  最初の実行でだけ出たもので、そのあいだ書き込みもいっしょにふさがれた（メタデータロック）。
  原因は確かめられていない — 直前の大量ロードの余波だと推測するだけである。だから指数の
  判定はしていない。
- 1 回の測定なので ±数十 % の誤差は見込む必要がある。傾向（定数 / 線形 / 超線形、書き込みが
  止まるかどうか）だけを使う。

### PostgreSQL の実測（2026-12-09、PostgreSQL 16.15、shared_buffers 8GiB、maintenance_work_mem 1GiB）

同じシードの同じデータ。ALTER のあいだ **書き込みと読み取り** をそれぞれ別のコネクションから
送り続けた。

| 操作 | 1,000 万行 | 1 億行 | 指数 k | 1 億行での書き込み / 読み取り最大待ち |
|---|---|---|---|---|
| テーブルサイズ | 1.44 GiB | 16.28 GiB | 1.05 | |
| 主キー 1 件の検索 | 0.12 ms | 0.20 ms | 0.21 定数 | |
| `COUNT(*)` | 0.22 s | 3.34 s | 1.17 線形 | |
| ADD COLUMN（NULL） | 0.00 s | 0.00 s | 定数 | 1 ms / 1 ms |
| `CREATE INDEX CONCURRENTLY` | 3.7 s | 44.6 s | 1.08 線形 | **1 ms / 3 ms** |
| `CREATE INDEX` | 2.3 s | 22.6 s | 0.99 線形 | **22.5 s** / 1 ms |
| `ALTER COLUMN TYPE` int↔bigint（再書き込み） | 9.0 s | 83.3 s | 0.97 線形 | **82.9 s / 82.9 s** |
| `VACUUM FULL`（再書き込み） | 7.7 s | 95.3 s | 1.09 線形 | **95.3 s / 95.3 s** |
| pg_dump | 5.7 s | 57.9 s | 1.01 線形 | |

ロード: 9,000 万行の COPY に 225 秒（40 万行/s）— MySQL の LOAD DATA（16.3 万行/s）の 2.5 倍。

MySQL と比べて読むところ

- **ロックの範囲が違う。** PG のテーブル再書き込み（`ALTER COLUMN TYPE`、`VACUUM FULL`）は
  ACCESS EXCLUSIVE なので **読み取りまで** ふさぐ（1 億行では 83〜95 秒のあいだ SELECT も
  止まる）。MySQL の `COPY` 再構築は書き込みだけをふさぎ、読み取りは通す。逆に PG には
  MySQL の `INPLACE, LOCK=NONE` のような組み込みのオンライン再構築がない（pg_repack の領域）。
- **インデックス追加は `CONCURRENTLY` が必須。** ふつうの `CREATE INDEX` は 2 倍速いが、
  そのあいだ書き込みが全部ふさがれる（22.5 秒）。`CONCURRENTLY` なら書き込みの待ちは 1ms。
- **PG のほうがずっと速く見えるが、条件が同じではない。** 再書き込み 83〜95 秒に対して
  MySQL の COPY は 671 秒、インデックスは 45 秒に対して 355 秒。原因の候補:
  ① PG の `maintenance_work_mem` 1GiB と並列インデックスビルドに対して、InnoDB の
  `innodb_sort_buffer_size` は既定 1MiB、
  ② PG は OS のページキャッシュもいっしょに使うので（この機械の RAM は 125GB）16GiB の
  テーブルが実質メモリにあり、MySQL は `O_DIRECT` なのでバッファプールの 8GiB しか
  使わなかった。だから MySQL で見えた「バッファプールを超えると超線形」が PG では
  出なかった（`COUNT(*)` の k=1.17）。
  エンジンの優劣ではなく、**設定とメモリ境界の違い** として読むべきである。

## ハードウェア障害（inject_hw_failure.sh + hw_probe.py）

専用の loop ディスクの上に device-mapper を重ね、その上に MySQL のデータディレクトリを置く。
dm のテーブルだけを差し替えて `dm-delay`（遅くなる）/ `dm-flakey`（ときどき失敗する）/
`dm-error`（全部失敗する）をかける。sysrq で本物のカーネルクラッシュも起こせる
（安全装置は別立て）。安全装置は 4 重: 専用の loop デバイスだけ / マーカーの検査 /
確認の入力 / crash は環境変数。

```bash
sudo scripts/inject_hw_failure.sh setup                       # 4GB の loop ディスク
docker compose --profile hw up -d scalelab-hw-mysql
python3 scripts/hw_probe.py --duration 150                     # 端末 1
sudo scripts/inject_hw_failure.sh scenario                     # 端末 2
sudo scripts/inject_hw_failure.sh teardown                     # 片付け
```

`scenario` は 基準線 20 秒 → disk-slow 100ms 30 秒 → restore 20 秒 → disk-flaky 5/2 30 秒 →
restore の順に進み、切り替えの時刻を `/var/tmp/scale-lab-hw/events.log` に残す。
`hw_probe.py` は sharding-lab の実際のサーキットブレーカを通して書き込みを送り、1 秒ごとに
成功 / 遅い成功 / 失敗 / 拒否と、遅延、ブレーカの状態を `results/hw-probe-<時刻>.csv` に書く。

### 実測（2026-12-09、`scenario` + `hw_probe.py`、書き込み = autocommit の INSERT 1 件、ブレーカ: 連続失敗 5 回 → OPEN 5 秒）

| 区間 | 書き込み成功/秒 | 遅延（p50） | 失敗 | ブレーカ |
|---|---|---|---|---|
| 正常 | 38〜39 | 5.9 ms | 0 | CLOSED |
| disk-slow 100ms | **2** | **520〜780 ms**（約 100 倍） | **0** | **CLOSED のまま** |
| disk-flaky 5s/2s の最初の down | 0 | — | 接続拒否 | 1 秒以内に OPEN |
| そのあと（restore 後を含む） | 0 | — | 接続拒否 | OPEN ↔ 試行呼び出しの失敗を繰り返す（26 回開いた） |

確かめたこと

1. **遅い成功ではブレーカは開かない。** disk-slow のあいだ書き込みは全部「成功」したが、
   スループットは 39 → 2 件/秒（95% 減）、1 件に 0.5〜0.8 秒。失敗が 0 なので、失敗カウントに
   基づくブレーカは最後まで CLOSED だった。呼ぶ側から見れば障害なのに、ブレーカから見れば
   正常である。遅延に基づく判定（Resilience4j の slowCallRate のような）が必要な理由。
2. **ときどきの I/O 失敗は「ときどきの障害」で終わらない。** 最初の down 区間で InnoDB が
   `fsync() returned EIO, aborting` で **自分から死んだ** — fsync が失敗したあとに書き続けると
   データが静かに壊れうるので、わざと abort する。接続拒否は即座の失敗なので、ブレーカは
   1 秒以内に OPEN になった（fail fast はちゃんと働いた）。
3. **ディスクを直しても DB は戻ってこない。** ext4 がジャーナル書き込みの失敗で
   `emergency_ro`（読み取り専用）に切り替わり、restore のあとも mysqld が
   `ibdata1 must be writable` で起動に失敗 → 再起動のループ。ハードウェアが戻っても、
   ファイルシステムの再マウント（fsck）という **人の手が必要な段** が残る。ブレーカは
   5 秒ごとに試行呼び出しを送り、失敗してまた開くのを繰り返しただけだった —
   ブレーカは障害を閉じ込めるだけで、直してはくれない。

### MySQL と PostgreSQL の同時実測（2026-12-09 09:52、同じ loop ディスクに二つのエンジンを載せて scenario を 1 回）

| 区間 | MySQL 8.0（O_DIRECT、コミットごとに fsync） | PostgreSQL 16（synchronous_commit=on） |
|---|---|---|
| 正常 | 39 件/s、5.5 ms | 44 件/s、3.0 ms |
| disk-slow 100ms | **2 件/s、510〜830 ms**、失敗 0、ブレーカ CLOSED | **4〜5 件/s、205〜250 ms**、失敗 0、ブレーカ CLOSED |
| disk-flaky の最初の down（00:53:20.34） | `fsync() returned EIO, aborting` | `PANIC: could not fdatasync file "000000010000000000000001"` |
| その直後 | コンテナ再起動 → `ibdata1 must be writable` を繰り返す | postmaster が **コンテナの再起動なしに** すぐクラッシュ復旧を試みる → `could not fsync ... Input/output error` → 失敗 → 再起動を繰り返す |
| restore 後 | 復旧しない（ext4 の `emergency_ro`） | 復旧しない（同じ理由） |

- **二つのエンジンはどちらも同じ 0.01 秒のうちに自分から死んだ。** fsync が失敗したあとに
  書き続けると、ページキャッシュとディスクが食い違ったまま「成功」を返すことになる
  （2018 年の PostgreSQL fsyncgate）。だから両方とも、続けるのではなく死ぬほうを選ぶ —
  PG は PANIC、InnoDB は abort。
- **遅いディスクでは PG の遅くなり方が 2 倍小さかった。** コミット 1 件あたりの同期 I/O は
  PG が WAL の fdatasync 1 回、InnoDB は redo の書き込みと fsync に O_DIRECT の経路が
  加わる。遅延が乗るディスクでは、コミットあたりの同期 I/O の回数がそのまま遅延の倍率に
  なる。どちらも失敗が 0 なので、ブレーカは最後まで CLOSED。
- **PG はプロセスの中でまず生き返ろうとする**（`restart_after_crash=on`、"all server processes
  terminated; reinitializing"）。ディスクが少し揺れただけなら MySQL より速く戻ってきた構造で
  ある。今回はファイルシステム自体が読み取り専用になったので、どちらも人の手が必要だった。

> もう一度動かすときは、ファイルシステムが読み取り専用になっているかもしれないので
> `teardown` → `setup` から始める。
> （`findmnt -o OPTIONS /var/tmp/scale-lab-hw/mnt` に `emergency_ro` が見えればその状態）
> 結果ファイル: `results/hw-probe-*.csv`（秒ごと）、`/var/tmp/scale-lab-hw/events.log`（切り替えの時刻）。
> 今回の実行は probe と scenario の開始がずれて、disk-slow の 30 秒のうち前の 20 秒だけが記録された。

## サーバパラメータの A/B（tuning_ab.py）

**クエリ・インデックス・実行計画のチューニングは別のプロジェクトの領域** である。ここでは
このラボと直接かみ合う **サーバパラメータの耐久性 ↔ スループットのトレードオフ** だけを扱う。

計測衛生: 一度に一つの変数だけ / ウォームアップ 1 回は捨てる / 繰り返したあとの中央値 /
変動係数（CV）が 20% を超えた結果は捨てる / 終わったら元の値に戻す。

```bash
python3 scripts/tuning_ab.py --var innodb_flush_log_at_trx_commit --values 1,2,0
python3 scripts/tuning_ab.py --var sync_binlog --values 1,0
python3 scripts/tuning_ab.py --db pg --var synchronous_commit --values on,off
```

対象は計測用のコンテナ（scalelab-mysql / scalelab-pg）。PG はセッションで変えられる変数
（`synchronous_commit`、`commit_delay` など）はセッションの `SET` で、リロードが必要な変数は
`ALTER SYSTEM` + `pg_reload_conf()` で変え、終わったら `ALTER SYSTEM RESET` で戻す。

### 実測（2026-12-09、この機械の NVMe、autocommit の INSERT 1,000 件 × ウォームアップ 1 + 3 回、CV はすべて 5% 以下）

| エンジン | 設定 | rows/s | 相対 | 耐久性 |
|---|---|---|---|---|
| MySQL 8.0（O_DIRECT） | `innodb_flush_log_at_trx_commit=1` | 200 | 1.00x | コミットごとに fsync、欠落 0 |
| | `=2` | 6,870 | 34x | OS のクラッシュで約 1 秒ぶん欠落 |
| | `=0` | 8,526 | 43x | mysqld のクラッシュだけでも約 1 秒ぶん欠落 |
| PostgreSQL 16 | `synchronous_commit=on` | 474 | 1.00x | コミットごとに WAL の fsync、欠落 0 |
| | `=off` | 8,365 | 18x | クラッシュで直近のコミットが欠落しうる、破損はしない |

- 同じ「コミットごとに fsync」なのに PG（474）が MySQL（200）より 2.4 倍速い。MySQL は
  コミットごとの redo ログの fsync に加えて、O_DIRECT と二重書きの経路を通る。これは
  この機械を基準にした相対値にすぎない。
- 緩めたときに得られる倍率（34x / 18x）が、下の古い測定（1.4x）よりずっと大きい。古い測定は
  fsync が安い環境（コンテナの既定ストレージ）で、この機械の NVMe では fsync 1 回が高い。
  **「緩めれば何倍」はストレージによって 1.4 倍にも 34 倍にもなる** — だから絶対値を
  持ち出してはいけない。
- PG は `synchronous_commit` をトランザクション単位で選べる（ログ性のデータだけ off にできる）。
  MySQL の `innodb_flush_log_at_trx_commit` はサーバ全体の設定である。

古い実測の例（2026-08、別のコンテナ環境、autocommit の INSERT 800 件 × 3 回）:

| innodb_flush_log_at_trx_commit | rows/s（中央値） | 相対 | 耐久性 |
|---|---|---|---|
| 1（コミットごとに fsync） | 1,603 | 1.00x | 欠落 0 — 決済系には必須 |
| 2（1 秒ごとに fsync） | 2,248 | 1.40x | OS のクラッシュで約 1 秒ぶん欠落 |
| 0（緩い） | 2,475 | 1.54x | いちばん危ない |

大量ロードのときに一時的に 2 に下げて、終わったら戻す理由がこの数字である。
絶対値は機械に依存するので、相対比較としてしか使わない。

## 検証レベル

**実行して確かめた（2026-12-09）**: 1,000 万行・1 億行の実際のロードと ALTER / COUNT /
ダンプの実測、compare の判定、dm-delay（disk-slow）・dm-flakey（disk-flaky）の障害注入と
ブレーカの観察、**tuning_ab の flush 方針 3 値の実測（上の表）**。
**実行して確かめた（PostgreSQL、2026-12-09）**: 1,000 万行・1 億行のロード・ALTER・ダンプ、
synchronous_commit の A/B、disk-slow・disk-flaky。
**未検証**: disk-error 単独、fill（ENOSPC）— 新しいスクリプトでは動かしていない、
sysrq のクラッシュ（意図的にやっていない）。
