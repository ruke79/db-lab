#!/usr/bin/env bash
# 3 つの実装（Spring / Python / Node）の Consistent Hashing のリングが、
# 同じ customer_id に対して同じシャードを返すかを検証する。
#
# DB もアプリの起動もなしにリングのロジックだけを純粋に比べるので、いつでも素早く走らせられる。
# （Java 17+, Python 3, Node 18+ が必要）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

KEYS="${1:-20000}"
SHARDS='"shard0","shard1","shard2","shard3"'

echo "[*] checking routing parity across the 3 implementations with ${KEYS} keys..."

# ---------- Java（基準） ----------
cat > "$WORK/RingParity.java" <<EOF
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;

public class RingParity {
    static long hash(String in) throws Exception {
        MessageDigest md5 = MessageDigest.getInstance("MD5");
        byte[] d = md5.digest(in.getBytes(StandardCharsets.UTF_8));
        long h = 0;
        for (int i = 0; i < 8; i++) h = (h << 8) | (d[i] & 0xff);
        return h;
    }
    public static void main(String[] a) throws Exception {
        NavigableMap<Long,String> ring = new TreeMap<>();
        String[] shards = {$SHARDS};
        for (String s : shards) for (int i = 0; i < 150; i++) ring.put(hash(s + "#vnode" + i), s);
        StringBuilder sb = new StringBuilder();
        for (int c = 1; c <= $KEYS; c++) {
            long h = hash(String.valueOf(c));
            var e = ring.ceilingEntry(h);
            if (e == null) e = ring.firstEntry();
            sb.append(e.getValue()).append("\n");
        }
        System.out.print(sb);
    }
}
EOF
java "$WORK/RingParity.java" > "$WORK/java.txt"

# ---------- Python ----------
cat > "$WORK/py.py" <<EOF
import sys
sys.path.insert(0, "$ROOT/python-app")
from app.ring import ConsistentHashRing
r = ConsistentHashRing([$SHARDS], 150)
with open("$WORK/py.txt", "w") as f:
    for c in range(1, $KEYS + 1):
        f.write(r.resolve(str(c)) + "\n")
EOF
python3 "$WORK/py.py"

# ---------- Node ----------
cat > "$WORK/node.mjs" <<EOF
import fs from "fs";
import { ConsistentHashRing } from "$ROOT/node-app/src/ring.js";
const r = new ConsistentHashRing([$SHARDS], 150);
const out = [];
for (let c = 1; c <= $KEYS; c++) out.push(r.resolve(String(c)));
fs.writeFileSync("$WORK/node.txt", out.join("\n") + "\n");
EOF
node "$WORK/node.mjs"

# ---------- 比較 ----------
fail=0
if diff -q "$WORK/java.txt" "$WORK/py.txt" > /dev/null; then
  echo "  [OK] Python == Java(Spring)"
else
  echo "  [FAIL] Python != Java(Spring)"; fail=1
fi
if diff -q "$WORK/java.txt" "$WORK/node.txt" > /dev/null; then
  echo "  [OK] Node == Java(Spring)"
else
  echo "  [FAIL] Node != Java(Spring)"; fail=1
fi

echo
echo "[*] per-shard distribution (checking how evenly consistent hashing spreads keys):"
sort "$WORK/java.txt" | uniq -c | awk '{printf "  %-8s %6d (%.2f%%)\n", $2, $1, $1/'"$KEYS"'*100}'

exit $fail
