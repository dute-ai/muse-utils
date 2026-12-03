#!/bin/bash
# Budgetor test suite: hook unit tests. Run from anywhere.
set -u
DIR="$(cd "$(dirname "$0")/.." && pwd)"
fails=0
python3 -m py_compile "$DIR/budgetor_hook.py" "$DIR/teams.py" \
    && echo "  ok: py_compile hook + teams" \
    || { echo "  FAIL: py_compile"; fails=$((fails+1)); }
python3 "$DIR/tests/test_hook.py" || fails=$((fails+1))
[ "$fails" -eq 0 ] && echo "budgetor tests: pass" || echo "budgetor tests: FAIL"
exit "$fails"
