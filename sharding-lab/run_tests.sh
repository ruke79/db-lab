#!/usr/bin/env bash
# テストスイート全体。CI にはこのスクリプト 1 つを噛ませればよい。
set -uo pipefail
cd "$(dirname "$0")"
fail=0

echo "-- Python (pytest if available, otherwise the lightweight runner) --"
if python3 -c "import pytest" 2>/dev/null; then
  python3 -m pytest tests/python -q || fail=1
else
  python3 tests/python/conftest_lite.py || fail=1
fi

echo "── Node (node:test) ──"
(cd node-app && node --test test/*.test.js) | tail -3 || fail=1

echo "── Spring (JUnit) ──"
if command -v mvn >/dev/null 2>&1; then
  (cd spring-app && mvn -q test) || fail=1
else
  echo "  [skip] mvn not found - run 'cd spring-app && mvn test' locally"
fi

echo; [ "$fail" -eq 0 ] && echo "ALL PASS" || echo "FAILURES"
exit $fail
