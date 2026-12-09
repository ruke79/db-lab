"""
防御的デュアルライト + 設定にもとづく読み取りの切り替え。

★ ここがもっとも事故を起こしやすい段だ（第 2 段）。
新しいカラムへの書き込みが失敗して例外を投げると、**既存の処理まで壊れる。**
そこで権威（authoritative）側の書き込み失敗だけを伝播させ、反対側は飲み込んで記録する。

些細に見えて重要な点 — **権威は読み取りの設定に追従する**:
  DUAL_WRITE / BACKFILLED: 読み取りが古いカラム → 古い書き込みの失敗は伝播、新しい側は防御
  READ_NEW:                読み取りが新しいカラム → 新しい書き込みの失敗は伝播、古い側は防御
なぜか: 読まれている側が静かに古くなると（書き込み失敗が飲み込まれると）利用者が古い
      データを見る。反対側が古くなるのは、ロールバックするまでは無害だ。

そしてデュアルライトは READ_NEW の間も続く。そうであってこそ、第 4 段で問題が起きて
読み取りを古いカラムへ戻しても（設定を戻すだけ）、古いカラムが最新でいられる。
"""
import logging
from typing import Callable, Optional

from .state import BACKFILLED, DUAL_WRITE, READ_NEW

logger = logging.getLogger("expand_contract")

_DUAL_STATES = {DUAL_WRITE, BACKFILLED, READ_NEW}


class DualWriteMetrics:
    """防御側の書き込み失敗のカウント。0 でなければ、バックフィル・カットオーバの前に原因を見るべき。"""

    def __init__(self):
        self.defensive_failures = 0
        self.last_error: Optional[str] = None

    def record(self, err: Exception):
        self.defensive_failures += 1
        self.last_error = f"{type(err).__name__}: {err}"


class DualWriter:
    def __init__(self, metrics: Optional[DualWriteMetrics] = None):
        self.metrics = metrics or DualWriteMetrics()

    def write(self, state: str, write_old: Callable, write_new: Callable):
        """
        state に応じて権威側・防御側を決めて書く。
        権威側の失敗 → そのまま伝播させる（リクエストを失敗させるのが正しい）
        防御側の失敗 → ログ + メトリクス。決して伝播させない
        """
        if state not in _DUAL_STATES:
            # デュアルライト区間でなければ古いカラムだけ（EXPANDED まで）
            write_old()
            return

        authoritative, defensive, def_name = (
            (write_new, write_old, "old") if state == READ_NEW
            else (write_old, write_new, "new")
        )
        authoritative()  # 失敗すればここで例外が伝播する — 本処理の失敗
        try:
            defensive()
        except Exception as err:  # noqa: BLE001 — 防御: 何が出ても本処理は生かす
            logger.warning("defensive write to column %s failed; the main operation still succeeded: %s", def_name, err)
            self.metrics.record(err)


class LegacyReadTracker:
    """
    READ_NEW 以降、古いカラムを読むコードが残っていないかを追跡する。
    第 5 段のゲート（「本当に誰も参照していない」）の根拠データ。
    """

    def __init__(self):
        self._count = 0

    def record(self, source: str = "unknown"):
        self._count += 1
        logger.warning("legacy column read detected (source=%s); remove this code before contract", source)

    def count_and_reset(self) -> int:
        """観測の窓を閉じ、カウントを回収する。"""
        c = self._count
        self._count = 0
        return c


def read_value(row: dict, state: str, old_col: str, new_col: str,
               tracker: Optional[LegacyReadTracker] = None):
    """設定（state）にもとづく読み取り。READ_NEW への切り替えと復帰が設定変更だけで済む。"""
    if state == READ_NEW:
        return row[new_col]
    return row[old_col]
