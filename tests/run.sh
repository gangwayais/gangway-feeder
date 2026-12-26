#!/usr/bin/env bash
# Runs all feeder tests, the three groups in parallel. Local only: the feeder talks
# to tests/fake_intake.py on this computer, never to the real Gangway AIS server.
#
#   bash tests/run.sh            (uses python3; set PYTHON=python3.9 to pick another)
set -eu

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
logs="$(mktemp -d "${TMPDIR:-/tmp}/gf-tests.XXXXXX")"
trap 'rm -rf "$logs"' EXIT

echo "Python: $("$PYTHON" --version 2>&1)"
pids=""
# The end-to-end tests are split by group so they run side by side.
for t in test_units test_install test_feeder.NoKey test_feeder.Delivers test_feeder.WrongKey \
         test_feeder.Redirect test_feeder.Outage test_feeder.Check test_feeder.Settings; do
    "$PYTHON" -m unittest -v "$t" >"$logs/$t.log" 2>&1 &
    pids="$pids $!:$t"
done

failed=0
for entry in $pids; do
    pid="${entry%%:*}"; name="${entry#*:}"
    if wait "$pid"; then
        echo "PASS  $name  ($(grep -E '^Ran ' "$logs/$name.log"))"
    else
        echo "FAIL  $name"
        cat "$logs/$name.log"
        failed=1
    fi
done

if command -v shellcheck >/dev/null 2>&1; then
    if shellcheck ../install.sh run.sh; then echo "PASS  shellcheck"; else echo "FAIL  shellcheck"; failed=1; fi
else
    echo "skip  shellcheck (not installed here; CI runs it)"
fi

[ "$failed" = 0 ] && echo "All tests passed." || echo "Some tests failed."
exit "$failed"
