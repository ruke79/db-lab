"""
書き込みフェンス（write fence）。

バックアップコーディネータが「全シャードで同時にスナップショットを固定する」短い
瞬間だけ書き込みを止める。読み取りは引き続き許す。

もっとも重要な安全性は**自動失効**だ:
コーディネータが死んだときフェンスが永遠に掛かったままなら、バックアップのために
サービスを止めたことになる。そこでフェンスは lease（貸与）として動く —
expires_at を過ぎたらアプリは無視する。

ファイルをポーリングする方式はルータ（migration.py）と同じ。複数のアプリ
インスタンスが同じファイルを見る。
"""
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

DEFAULT_FENCE_PATH = Path(__file__).resolve().parents[2] / "config" / "fence_state.json"


class WriteFenced(Exception):
    """書き込みが一時的に遮断された状態。アプリは 503 + Retry-After で応答すべき。"""

    def __init__(self, retry_after: float, fence_id: str):
        self.retry_after = max(0.1, retry_after)
        self.fence_id = fence_id
        super().__init__(
            f"backup snapshot in progress (fence={fence_id}); "
            f"retry in {self.retry_after:.1f}s"
        )


class WriteFence:
    def __init__(self, path=None, poll_interval: float = 0.25):
        self._path = Path(path or os.environ.get("FENCE_STATE", DEFAULT_FENCE_PATH))
        self._poll = poll_interval
        self._lock = threading.Lock()
        # (fenced, fence_id, expires_at) のスナップショット。ルータと同じ不変タプル差し替えのパターン。
        self._snap = (False, "", 0.0)
        self._last_check = 0.0
        self._mtime = None

    # ------------------------------------------------------------------ #
    def _maybe_reload(self):
        now = time.time()
        if now - self._last_check < self._poll:
            return
        self._last_check = now
        with self._lock:
            try:
                mtime = self._path.stat().st_mtime
            except FileNotFoundError:
                self._snap = (False, "", 0.0)
                self._mtime = None
                return
            if mtime == self._mtime:
                return
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except (json.JSONDecodeError, OSError):
                # コーディネータが書き込み中かもしれない。既存の状態を保ち、次のポーリングで再試行する。
                return
            self._mtime = mtime
            self._snap = (
                bool(raw.get("fenced", False)),
                str(raw.get("fence_id", "")),
                float(raw.get("expires_at", 0.0)),
            )

    # ------------------------------------------------------------------ #
    def is_fenced(self) -> bool:
        """いま書き込みが止められているか。失効したフェンスは無いものとして扱う（安全弁）。"""
        self._maybe_reload()
        fenced, _, expires_at = self._snap
        if not fenced:
            return False
        # ★ 要となる安全弁: コーディネータが死んでも、ここで自動的に解除される。
        return time.time() < expires_at

    def check(self) -> None:
        """書き込み経路の入口で呼ぶ。フェンス中なら WriteFenced を投げる。"""
        self._maybe_reload()
        fenced, fence_id, expires_at = self._snap
        if not fenced:
            return
        remaining = expires_at - time.time()
        if remaining <= 0:
            return  # 失効済み -> 通過
        raise WriteFenced(retry_after=remaining, fence_id=fence_id)

    def info(self) -> dict:
        self._maybe_reload()
        fenced, fence_id, expires_at = self._snap
        active = fenced and time.time() < expires_at
        return {
            "fenced": active,
            "fenceId": fence_id if active else None,
            "expiresInSeconds": round(max(0.0, expires_at - time.time()), 2) if active else 0,
            # ファイル上は fenced=true だが失効している場合を区別して見せる（デバッグ用）
            "staleFencePresent": fenced and not active,
        }


# アプリのグローバルインスタンス
FENCE = WriteFence()


# ---------------------------------------------------------------------- #
# コーディネータ側のユーティリティ（バックアップスクリプトが使う）
# ---------------------------------------------------------------------- #
def acquire(fence_id: str, ttl_seconds: float, path=None, reason: str = "") -> None:
    """フェンスを掛ける。アトミックな書き込み（一時ファイル + rename）で部分読み取りを防ぐ。"""
    p = Path(path or os.environ.get("FENCE_STATE", DEFAULT_FENCE_PATH))
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fenced": True,
        "fence_id": fence_id,
        "issued_at": time.time(),
        "expires_at": time.time() + ttl_seconds,
        "reason": reason,
    }
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, p)  # アトミックな差し替え


def renew(fence_id: str, ttl_seconds: float, path=None) -> None:
    """フェンスの失効を延長する（ダンプが想定より長引いたとき）。lease の更新。"""
    acquire(fence_id, ttl_seconds, path=path, reason="renew")


def release(path=None) -> None:
    """フェンスを解除する。"""
    p = Path(path or os.environ.get("FENCE_STATE", DEFAULT_FENCE_PATH))
    payload = {"fenced": False, "fence_id": "", "issued_at": time.time(), "expires_at": 0}
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, p)
