# Expand/Contract マイグレーション

**原則**: 新旧どちらのコードでも動くスキーマの状態を一度経由してから、古いほうを消す。
**本質**: 各段が独立にロールバックできる。一気に移すと、問題が起きたときに戻す手段が
ない。段に分けることで、いつでも「今の一歩前」へ帰れる。

例題: `amount DECIMAL(12,2)` → `amount_cents BIGINT`（型変更の古典的な事例）

---

## 5 つの段とロールバックの手段

| 段 | 状態 | すること | ロールバックの手段 | 危険度 |
|---|---|---|---|---|
| 1 | EXPANDED | 新しいカラムを足す | 新カラムを DROP（誰も使っていないので安全） | 低 — 既存の読み書きに影響しない |
| 2 | DUAL_WRITE | 新旧の両方に書く | 新しいほうへの書き込みを止める（設定だけ） | ★★ **もっとも事故りやすい** |
| 3 | BACKFILLED | 既存データをバックフィル | 何もしない（埋めたデータは無害） | 負荷に注意（バッチ + スロットル） |
| 4 | READ_NEW | 新しいカラムだけを読む | **設定を戻すだけ → 即時** | ★ 実質的な「デプロイ」 |
| 5 | CONTRACTED | 古いカラムを削除 | **無い — point of no return** | ゲートを最も厳しく |

## フレームワーク（`expand_contract/`）

```
state.py      状態機械 — 前進のゲート + 1 コマのロールバック（飛ばす API がそもそも無い）
dualwrite.py  防御的な二重書き込み + 設定に基づく読み取り + 旧カラム参照の追跡
backfill.py   冪等なバッチバックフィル + チェックポイントからの再開 + 整合の検証
```

### 設計の中で微妙だが大事な三つ

**① 権威（authoritative）は読み取りの設定について動く。**
第 2 段での「新しいカラムへの書き込みは失敗しても本処理に影響させない」は話の半分だ。
第 4 段で読み取りが新しいカラムへ移ると、**権威が裏返る** — こんどは新カラムへの
書き込みの失敗がリクエストの失敗であるべきで、旧カラムへの書き込みが防御の対象になる。
読まれている側が静かに古くなれば、利用者が古いデータを見ることになるからだ。

**② 二重書き込みは READ_NEW の間も続ける。**
「第 4 段は設定を戻すだけで即ロールバック」が成り立つための前提条件だ。読み取りを
切り替えた時点で旧カラムへの書き込みを止めてしまうと、ロールバックしたときに旧カラムが
古くなっている。テスト `test_read_switch_rollback_serves_fresh_old_data` がこの性質を
固定している。

**③ バックフィルの NULL フィルタが最新値を守る。**
`WHERE new_col IS NULL` は冪等性のためだけではなく、**二重書き込みが先に書いた最新の値を
古い old の値で上書きしないこと** も保証する。バックフィルとリアルタイムの書き込みが
競走する区間で、このフィルタが無いと静かなデータの破損が生まれる。

## N 個のシャードでの追加の規則

シャードが 4 つなら第 1 段の DDL も 4 回だ。**一部のシャードにしか当たっていない状態で
二重書き込みを入れると、未適用のシャードでは新カラムへの書き込みが全部失敗する。**
だから状態機械が `mark_ddl(EXPANDED, shard)` でシャードごとの完了を追い、全シャードが
終わるまで DUAL_WRITE への前進を拒む（`GateError`）。第 5 段の DDL も同じだ。

DDL を実行する手段は既存の `scripts/migrate_schema.py`（シャードごとのバージョン表 +
ドリフトの検出）をそのまま使う。このフレームワークは「いつ実行してよいか」を管理し、
migrate_schema は「全シャードへ同じ順序で」を管理する。

## 第 5 段のゲート — 「本当に誰も参照していない」のコード化

古いカラムの削除は戻せないので、三つの条件をすべて要求する:

1. **観察期間の経過**（`min_observe_seconds`）— READ_NEW のあと十分な期間
2. **観察の窓の中で旧カラムの参照が 0 件** — `LegacyReadTracker` がその根拠になる。
   まだ移していないバッチやレポートのコードが旧カラムを読めばカウントが残り、
   ゲートが削除を拒む。本番ではこのカウンタを `/metrics` に出し、Grafana で 0 であることを
   目で確かめてから進む。
3. **正確な確認の文言** — `CONTRACT <マイグレーション名>`

## 使う流れ（擬似コード）

```python
ec = ExpandContract(name="amount_cents", old_col="amount", new_col="amount_cents",
                    shards=[...], path=Path("config/migration_amount_cents.json"))

ec.advance()                                  # → EXPANDED
for s in ec.shards:
    run_ddl(s, "ALTER TABLE orders ADD amount_cents BIGINT NULL")
    ec.mark_ddl(EXPANDED, s)
ec.advance()                                  # → DUAL_WRITE（全シャードのゲートを通過）

# アプリ: 書き込みの経路を DualWriter.write(ec.state, write_old, write_new) に替える

rep = backfill_shard(...)                     # シャードごとに、夜間に、バッチ + スロットル
ec.advance(backfill_complete=rep.complete)    # → BACKFILLED

bad = parity_check(sample_rows, "amount", "amount_cents", to_cents)
ec.advance(parity_ok=not bad)                 # → READ_NEW（「デプロイ」の瞬間）

# ... 十分な観察期間、legacy カウンタが 0 であることの確認 ...
ec.advance(legacy_reads_in_window=0, observed_seconds=..., min_observe_seconds=...,
           confirm="CONTRACT amount_cents")   # → CONTRACTED、そのあと DROP COLUMN
```

問題が起きたら、どの段でも `ec.rollback()` — ちょうど 1 コマだけ戻る。

## 検証のレベル

**実行して検証した**（`tests/python/test_expand_contract.py`、20 件すべて通過）:

- 前進のゲート 4 種（シャード DDL の完全性 / バックフィルの報告 / 整合 / contract の 3 条件）
- すべての段での 1 コマのロールバック、CONTRACTED のロールバックの拒否、飛ばせないこと（API の構造として）
- ★ 防御的な書き込みの失敗が本処理を壊さないこと + 失敗回数の記録
- ★ READ_NEW での権威の反転（新の失敗は伝播 / 旧の失敗は防御）
- ★ READ_NEW からのロールバック後に旧カラムが最新であること（二重書き込みを続けた効果）
- バックフィルの冪等性 / 二重書き込みの値を上書きしないこと / チェックポイントからの再開
- 整合の検証が、不一致とバックフィルの漏れ（NULL）の両方を検出すること
- legacy 参照があるときに contract を止め、取り除いたあと通ること

**実際の MySQL 8.0 で検証済み**（`scripts/expand_contract_mysql.py`、apt で入れた MySQL +
4 シャードの DB × 20,000 行で全サイクルを実測）:

| 段 | 実測の結果 |
|---|---|
| 1 EXPAND | ALTER ADD COLUMN がシャードあたり 20〜25ms |
| 2 DUAL_WRITE | **本物の SQL エラー**（Unknown column）を防御的に飲み込み、本 INSERT のコミットを確認 |
| 3 BACKFILL | 80,001 行 / 4.0s（毎秒 約 20,000 行、batch 2000）、再実行は 0 件（冪等）、二重書き込みが先に書いた値を上書きしない |
| 4 READ_NEW | 整合の全件検証で不一致 0 件 → 切り替え → **ロールバック後に旧カラムが最新であることの確認** |
| 5 CONTRACT | legacy 参照があるとゲートが拒否 → 通過後の DROP COLUMN が 21〜24ms |

環境の再現: `sudo scripts/setup_local_mysql.sh`（Docker 不要。apt の MySQL 1 台に DB を
4 つ作ってシャードを真似る — DDL とバックフィルの検証には十分だ）。

実行中に見つけたことが二つ。(a) バックフィルの UPDATE は `INSERT..ON DUPLICATE` ではなく
CASE によるバッチ UPDATE が定石だ — NOT NULL カラムの既定値の問題で前者は失敗する。
(b) READ_NEW の二重書き込みのデモに INSERT を使うと順序への依存（行が無ければ UPDATE
できない）に引っかかる — 新規の INSERT は 1 文で両カラムを埋め、DualWriter は更新の経路に使う。

**未検証のまま残ること**: 本当に複数の MySQL インスタンス（シャードごとの GTID、
個別の障害）の上での挙動、アプリの repository の書き込み経路への統合（例題の水準にとどまる）。
