import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

import yaml

DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parent.parent.parent / "config" / "shards.yml"
)

# shards.yml の中の ${VAR}, ${VAR:-既定値}, ${VAR-既定値} を置換する。
# ポートを .env の一箇所だけ直せば compose とアプリが一緒に追従するようにするため。
# docker compose と文法・意味をあえて揃えてある:
#   ${VAR:-既定値}  VAR が無いか空文字列なら既定値
#   ${VAR-既定値}   VAR が無いときだけ既定値（空文字列は空の値のまま）
# 後者が必要な理由: multi-instance mysqld は root パスワードが空文字列なので、
# SHARD_PASSWORD="" を「設定なし」として扱ってはいけない。
_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?)-([^}]*))?\}")


def expand_env(value: Any) -> Any:
    """文字列中の ${VAR:-既定値} / ${VAR-既定値} を環境変数で置換する。dict / list は再帰処理。"""
    if isinstance(value, str):
        def sub(m: "re.Match[str]") -> str:
            var, colon, default = m.group(1), m.group(2), m.group(3)
            resolved = os.environ.get(var)
            unset = resolved is None or (colon == ":" and resolved == "")
            if unset:
                if default is None:
                    raise KeyError(
                        f"shards.yml requires environment variable {var}, but it is unset and has no default."
                    )
                resolved = default
            return resolved
        return _VAR_RE.sub(sub, value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


@dataclass(frozen=True)
class ShardDef:
    id: str
    host: str
    port: int
    database: str
    user: str
    password: str


@dataclass(frozen=True)
class Settings:
    shards: List[ShardDef]
    virtual_nodes: int


def load_settings() -> Settings:
    path = Path(os.environ.get("SHARDS_CONFIG", DEFAULT_CONFIG_PATH))
    with open(path, "r", encoding="utf-8") as f:
        raw = expand_env(yaml.safe_load(f))

    # 置換後の port は文字列なので戻す。
    shards = [ShardDef(**{**s, "port": int(s["port"])}) for s in raw["shards"]]
    virtual_nodes = raw.get("ring", {}).get("virtual_nodes", 150)
    return Settings(shards=shards, virtual_nodes=virtual_nodes)
