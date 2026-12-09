"""
Expand/Contract マイグレーションのテスト。

原則を、実行できる断言として固定する:
  1. 各段が独立にロールバックできる（CONTRACTED を除く — point of no return）
  2. 第 2 段（デュアルライト）: 防御側の書き込み失敗が本処理を壊さない
  3. 権威は読み取りの設定に追従する（READ_NEW では新しいカラムの失敗が伝播すべき）
  4. READ_NEW のロールバックは設定を戻すだけで即座に — そして古いカラムが古びていないこと
  5. バックフィルは冪等で、デュアルライトが先に書いた最新の値を上書きしない
  6. 第 5 段のゲート: 古いカラムの参照が観測の窓で 0 のときだけ削除できる

例に使うマイグレーション: amount DECIMAL(12,2) → amount_cents BIGINT（型変更の古典的な例）
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest
from expand_contract.backfill import backfill_shard, parity_check
from expand_contract.dualwrite import (DualWriter, DualWriteMetrics,
                                       LegacyReadTracker, read_value)
from expand_contract.state import (BACKFILLED, BASELINE, CONTRACTED, DUAL_WRITE,
                                   EXPANDED, READ_NEW, ExpandContract, GateError,
                                   TransitionError)

SHARDS = ["shard0", "shard1", "shard2", "shard3"]


def make(path=None, state=BASELINE):
    ec = ExpandContract(name="amount_cents", old_col="amount", new_col="amount_cents",
                        shards=list(SHARDS), path=path)
    ec.state = state
    return ec


def to_cents(amount):
    return int(round(float(amount) * 100))


# ====================================================================== #
# 状態機械: 前進のゲート
# ====================================================================== #

def test_full_forward_walk_with_gates():
    """ゲートをすべて満たしながら BASELINE → CONTRACTED まで走り切る。"""
    ec = make()
    assert ec.advance() == EXPANDED
    for s in SHARDS:
        ec.mark_ddl(EXPANDED, s)
    assert ec.advance() == DUAL_WRITE
    assert ec.advance(backfill_complete=True) == BACKFILLED
    assert ec.advance(parity_ok=True) == READ_NEW
    assert ec.advance(legacy_reads_in_window=0, observed_seconds=100,
                      min_observe_seconds=60,
                      confirm="CONTRACT amount_cents") == CONTRACTED


def test_dual_write_blocked_until_all_shards_expanded():
    """★ 一部のシャードだけに DDL を当てた状態でデュアルライトを入れると、そのシャードで全部失敗する。
    全シャード完了まで前進を拒否しなければならない（ドリフト防止）。"""
    ec = make(state=EXPANDED)
    ec.mark_ddl(EXPANDED, "shard0")
    ec.mark_ddl(EXPANDED, "shard1")   # shard2, shard3 は未適用
    with pytest.raises(GateError):
        ec.advance()
    assert set(ec.ddl_pending(EXPANDED)) == {"shard2", "shard3"}
    ec.mark_ddl(EXPANDED, "shard2")
    ec.mark_ddl(EXPANDED, "shard3")
    assert ec.advance() == DUAL_WRITE


def test_read_new_requires_parity():
    """第 4 段は実質的な「デプロイ」だ。整合の検証なしに読み取りの切り替えを拒否する。"""
    ec = make(state=BACKFILLED)
    with pytest.raises(GateError):
        ec.advance()
    assert ec.advance(parity_ok=True) == READ_NEW


def test_backfilled_requires_report():
    ec = make(state=DUAL_WRITE)
    with pytest.raises(GateError):
        ec.advance()


# ====================================================================== #
# 状態機械: ロールバック — 「常に一歩前へ」
# ====================================================================== #

def test_every_stage_rolls_back_exactly_one_step():
    ec = make(state=READ_NEW)
    assert ec.rollback() == BACKFILLED
    assert ec.rollback() == DUAL_WRITE
    assert ec.rollback() == EXPANDED
    assert ec.rollback() == BASELINE
    with pytest.raises(TransitionError):
        ec.rollback()  # BASELINE より前は無い


def test_contracted_is_point_of_no_return():
    """古いカラムを消したあとは戻せない。だからこそゲートがもっとも厳しい。"""
    ec = make(state=CONTRACTED)
    with pytest.raises(TransitionError):
        ec.rollback()


def test_state_survives_reload():
    """状態ファイルの保存と復元 — 運用が中断しても続きから進められなければならない。"""
    d = Path(tempfile.mkdtemp())
    ec = make(path=d / "mig.json")
    ec.advance()
    ec.mark_ddl(EXPANDED, "shard0")
    loaded = ExpandContract.load(d / "mig.json")
    assert loaded.state == EXPANDED
    assert loaded.ddl_applied[EXPANDED] == ["shard0"]


# ====================================================================== #
# デュアルライト — ★ もっとも事故を起こしやすい段
# ====================================================================== #

def test_defensive_new_write_failure_does_not_break_main_write():
    """★★ 要点: 新しいカラムの書き込みが失敗しても、本処理（古いカラムの書き込み）は成功しなければならない。"""
    store = {}
    dw = DualWriter()

    def write_old():
        store["amount"] = 19.99

    def write_new_boom():
        raise RuntimeError("new column constraint violated")

    dw.write(DUAL_WRITE, write_old, write_new_boom)   # 例外が伝播したらテストは失敗
    assert store["amount"] == 19.99                    # 本処理は成功している
    assert dw.metrics.defensive_failures == 1          # 失敗は記録されている
    assert "RuntimeError" in dw.metrics.last_error


def test_authoritative_old_write_failure_propagates_in_dual_write():
    """逆に、読まれている側（古いカラム）の失敗はリクエストの失敗が正しい — 飲み込んではいけない。"""
    dw = DualWriter()
    with pytest.raises(RuntimeError):
        dw.write(DUAL_WRITE,
                 lambda: (_ for _ in ()).throw(RuntimeError("old down")),
                 lambda: None)


def test_authority_flips_after_read_switch():
    """★ READ_NEW では権威が反転する: 新しいカラムの失敗は伝播、古いカラムの失敗は防御。
    （読まれている側が静かに古くなると、利用者が古いデータを見る）"""
    store = {}
    dw = DualWriter()

    # 新しい側（権威）の失敗 → 伝播
    with pytest.raises(RuntimeError):
        dw.write(READ_NEW,
                 lambda: store.__setitem__("amount", 5.00),
                 lambda: (_ for _ in ()).throw(RuntimeError("new down")))

    # 古い側（防御）の失敗 → 飲み込む。新しい書き込みは成功
    dw2 = DualWriter()
    dw2.write(READ_NEW,
              lambda: (_ for _ in ()).throw(RuntimeError("old down")),
              lambda: store.__setitem__("amount_cents", 500))
    assert store["amount_cents"] == 500
    assert dw2.metrics.defensive_failures == 1


def test_no_dual_write_before_stage2():
    """EXPANDED までは新しいカラムに書かない（第 1 段: 既存の読み書きに影響しない）。"""
    calls = []
    dw = DualWriter()
    dw.write(EXPANDED, lambda: calls.append("old"), lambda: calls.append("new"))
    assert calls == ["old"]


# ====================================================================== #
# READ_NEW のロールバック — 設定を戻すだけで即座に。そしてデータが古びていないこと
# ====================================================================== #

def test_read_switch_rollback_serves_fresh_old_data():
    """★ 第 4 段で問題が起きた → 設定だけを戻す。これが成り立つには READ_NEW の間も
    デュアルライトが続き、古いカラムが最新でなければならない。それを実際に検証する。"""
    ec = make(state=READ_NEW)
    dw = DualWriter()
    row = {}

    # READ_NEW の状態で書き込みが起きる — 両方に書かれなければならない
    dw.write(ec.state,
             lambda: row.__setitem__("amount", 42.50),
             lambda: row.__setitem__("amount_cents", 4250))
    assert read_value(row, ec.state, "amount", "amount_cents") == 4250  # 新しいカラムから読んでいる

    # 問題が起きた！ 設定をロールバックする
    ec.rollback()
    assert ec.state == BACKFILLED
    # 古いカラムから読むが — 値は最新（42.50）だ。デュアルライトが続いていたからだ。
    assert read_value(row, ec.state, "amount", "amount_cents") == 42.50


# ====================================================================== #
# バックフィル — 冪等、最新値の保存、再開
# ====================================================================== #

class FakeShard:
    """new_col IS NULL のフィルタを持つ偽のシャード。"""

    def __init__(self, rows):  # rows: {id: {"amount": x, "amount_cents": None|int}}
        self.rows = rows
        self.fetch_calls = 0

    def fetch_batch(self, after_id, limit):
        self.fetch_calls += 1
        out = [(rid, r["amount"]) for rid, r in sorted(self.rows.items())
               if rid > after_id and r["amount_cents"] is None]
        return out[:limit]

    def apply_batch(self, pairs):
        for rid, val in pairs:
            self.rows[rid]["amount_cents"] = val


def test_backfill_fills_all_and_is_idempotent():
    shard = FakeShard({i: {"amount": i * 1.5, "amount_cents": None} for i in range(1, 251)})
    rep = backfill_shard("shard0", shard.fetch_batch, shard.apply_batch,
                         to_cents, batch_size=100)
    assert rep.processed == 250 and rep.batches == 3
    assert all(r["amount_cents"] == to_cents(r["amount"]) for r in shard.rows.values())

    # 再実行 — 対象が無いはず（冪等）
    rep2 = backfill_shard("shard0", shard.fetch_batch, shard.apply_batch,
                          to_cents, batch_size=100)
    assert rep2.processed == 0


def test_backfill_never_overwrites_dual_written_fresh_value():
    """★ 微妙なバグの防止: デュアルライトが既に書いた行（最新）を、
    バックフィルが古い old の値で上書きしてはいけない。NULL フィルタがそれを保証する。"""
    shard = FakeShard({
        1: {"amount": 10.00, "amount_cents": None},   # バックフィルの対象
        2: {"amount": 99.99, "amount_cents": 12345},  # デュアルライトが既に書いた（値が違う = より新しい）
    })
    backfill_shard("shard0", shard.fetch_batch, shard.apply_batch, to_cents)
    assert shard.rows[1]["amount_cents"] == 1000      # 埋まった
    assert shard.rows[2]["amount_cents"] == 12345     # ★ 上書きされていない


def test_backfill_resumes_from_checkpoint():
    """途中で死んでもチェックポイントから再開する。"""
    shard = FakeShard({i: {"amount": float(i), "amount_cents": None} for i in range(1, 101)})
    ckpt = {}

    # 最初のバッチだけを処理して「死んだ」と仮定する
    rows = shard.fetch_batch(0, 40)
    shard.apply_batch([(rid, to_cents(v)) for rid, v in rows])
    ckpt["last_id"] = rows[-1][0]
    assert ckpt["last_id"] == 40

    # 再開 — 41 番から
    rep = backfill_shard("shard0", shard.fetch_batch, shard.apply_batch,
                         to_cents, batch_size=40, checkpoint=ckpt)
    assert rep.processed == 60
    assert ckpt["last_id"] == 100


def test_parity_check_catches_mismatch_and_missing():
    """READ_NEW のゲートの根拠: 値の不一致とバックフィルの漏れ（NULL）の両方を捉える。"""
    sample = [
        {"id": 1, "amount": 10.00, "amount_cents": 1000},   # OK
        {"id": 2, "amount": 20.00, "amount_cents": 1999},   # 不一致
        {"id": 3, "amount": 30.00, "amount_cents": None},   # バックフィルの漏れ
    ]
    bad = parity_check(sample, "amount", "amount_cents", to_cents)
    assert [b["id"] for b in bad] == [2, 3]


# ====================================================================== #
# 第 5 段のゲート — 「本当に誰も参照していない」のコード化
# ====================================================================== #

def test_contract_blocked_while_legacy_reads_exist():
    """★ 観測の窓で古いカラムの参照が 1 件でもあれば、削除を拒否する。"""
    ec = make(state=READ_NEW)
    tracker = LegacyReadTracker()

    # まだ移行していないバッチのコードが古いカラムを読んでいると仮定する
    tracker.record(source="nightly_report.py")
    tracker.record(source="nightly_report.py")

    with pytest.raises(GateError):
        ec.advance(legacy_reads_in_window=tracker.count_and_reset(),
                   observed_seconds=999, min_observe_seconds=60,
                   confirm="CONTRACT amount_cents")
    assert ec.state == READ_NEW  # 状態は変わらない

    # そのコードを直したあと、次の観測の窓はきれい → 通過
    assert ec.advance(legacy_reads_in_window=tracker.count_and_reset(),
                      observed_seconds=999, min_observe_seconds=60,
                      confirm="CONTRACT amount_cents") == CONTRACTED


def test_contract_blocked_before_observation_window():
    """十分な期間を観測する前なら、参照が 0 でも拒否する。"""
    ec = make(state=READ_NEW)
    with pytest.raises(GateError):
        ec.advance(legacy_reads_in_window=0, observed_seconds=30,
                   min_observe_seconds=86400, confirm="CONTRACT amount_cents")


def test_contract_requires_exact_confirm_phrase():
    ec = make(state=READ_NEW)
    with pytest.raises(GateError):
        ec.advance(legacy_reads_in_window=0, observed_seconds=999,
                   min_observe_seconds=0, confirm="yes")


def test_illegal_jump_impossible_by_construction():
    """一度に複数の段を飛ばす API がそもそも無い — advance は常に一段だけ。"""
    ec = make()
    ec.advance()
    assert ec.state == EXPANDED  # BASELINE からはどんな引数を与えても EXPANDED までしか進まない
