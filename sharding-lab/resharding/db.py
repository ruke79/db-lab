"""シャード DB 接続のヘルパ。コーディネータ専用（アプリと違い、プールなしの素のコネクションを使う）。"""
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List

import mysql.connector
import yaml

DEFAULT_SHARDS_CONFIG = Path(__file__).resolve().parent.parent / "config" / "shards.yml"

# ${VAR:-既定値} の置換は python-app の実装をそのまま再利用する。
# 複製を作ると、アプリとコーディネータが同じ shards.yml を違うふうに読む危険がある。
_PYTHON_APP = Path(__file__).resolve().parent.parent / "python-app"
if str(_PYTHON_APP) not in sys.path:
    sys.path.insert(0, str(_PYTHON_APP))

from app.config import expand_env  # noqa: E402


def load_shard_registry() -> Dict[str, dict]:
    path = Path(os.environ.get("SHARDS_CONFIG", DEFAULT_SHARDS_CONFIG))
    with open(path, "r", encoding="utf-8") as f:
        raw = expand_env(yaml.safe_load(f))
    return {s["id"]: {**s, "port": int(s["port"])} for s in raw["shards"]}


@contextmanager
def connect(shard_id: str, registry: Dict[str, dict] = None):
    reg = registry or load_shard_registry()
    if shard_id not in reg:
        raise KeyError(f"config/shards.yml has no definition for '{shard_id}'")
    s = reg[shard_id]
    conn = mysql.connector.connect(
        host=s["host"],
        port=s["port"],
        database=s["database"],
        user=s["user"],
        password=s["password"],
        autocommit=False,
    )
    try:
        yield conn
    finally:
        conn.close()


def fetch_all_customer_ids(shard_ids: List[str]) -> Dict[str, List[int]]:
    """各シャードが保持している distinct な customer_id の一覧"""
    reg = load_shard_registry()
    result = {}
    for sid in shard_ids:
        with connect(sid, reg) as conn:
            cur = conn.cursor()
            cur.execute("SELECT DISTINCT customer_id FROM orders")
            result[sid] = [r[0] for r in cur.fetchall()]
            cur.close()
    return result
