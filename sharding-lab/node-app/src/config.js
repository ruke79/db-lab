import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";
import yaml from "js-yaml";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DEFAULT_CONFIG_PATH = path.resolve(__dirname, "..", "..", "config", "shards.yml");

// shards.yml の中の ${VAR}, ${VAR:-既定値}, ${VAR-既定値} を置換する。
// ポートを .env の一箇所だけ直せば compose とアプリが一緒に追従するようにするため。
// docker compose と文法・意味をあえて揃えてある（Python 実装とも挙動が同じでなければならない）:
//   ${VAR:-既定値}  VAR が無いか空文字列なら既定値
//   ${VAR-既定値}   VAR が無いときだけ既定値（空文字列は空の値のまま）
// 後者が必要な理由: multi-instance mysqld は root パスワードが空文字列なので、
// SHARD_PASSWORD="" を「設定なし」として扱ってはいけない。
const VAR_RE = /\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?)-([^}]*))?\}/g;

export function expandEnv(value) {
  if (typeof value === "string") {
    return value.replace(VAR_RE, (_, name, colon, fallback) => {
      const resolved = process.env[name];
      const unset = resolved === undefined || (colon === ":" && resolved === "");
      if (!unset) return resolved;
      if (fallback === undefined) {
        throw new Error(`shards.yml requires environment variable ${name}, but it is unset and has no default.`);
      }
      return fallback;
    });
  }
  if (Array.isArray(value)) return value.map(expandEnv);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, expandEnv(v)]));
  }
  return value;
}

export function loadSettings() {
  const configPath = process.env.SHARDS_CONFIG || DEFAULT_CONFIG_PATH;
  const raw = expandEnv(yaml.load(fs.readFileSync(configPath, "utf8")));

  return {
    // 置換後の port は文字列なので戻す。
    shards: raw.shards.map((s) => ({ ...s, port: Number(s.port) })),
    virtualNodes: raw.ring?.virtual_nodes ?? 150,
  };
}
