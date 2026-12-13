#!/usr/bin/env bash
# scripts/e2e_test.sh: CLI end-to-end smoke tests, run by the pre-push hook.
# Every factory_kit CLI and each of its subcommands must answer --help, and an
# unknown subcommand must exit non-zero. Only --help is called: the real
# subcommands read and write operator state, GitHub and Telegram.
set -uo pipefail

PASSED=0; FAILED=0
pass() { echo "  ok   $1"; PASSED=$((PASSED + 1)); }
fail() { echo "  FAIL $1"; FAILED=$((FAILED + 1)); }
check() {
  local desc="$1"; shift
  if "$@" >/dev/null 2>&1; then pass "$desc"; else fail "$desc (cmd: $*)"; fi
}

echo "=== CLI E2E tests ==="
for mod in factory_kit.setup factory_kit.run; do
  check "$mod --help" python3 -m "$mod" --help
  subs=$(python3 -m "$mod" --help 2>/dev/null | grep -o '{[^}]*}' | head -1 | tr -d '{}' | tr ',' ' ')
  if [ -z "$subs" ]; then fail "$mod lists its subcommands"; continue; fi
  for sub in $subs; do
    check "$mod $sub --help" python3 -m "$mod" "$sub" --help
  done
  if python3 -m "$mod" no-such-subcommand >/dev/null 2>&1; then
    fail "$mod rejects an unknown subcommand"
  else
    pass "$mod rejects an unknown subcommand"
  fi
done
check "factory_kit.verification.testguard --help" python3 -m factory_kit.verification.testguard --help

echo "=== Results: ${PASSED} passed, ${FAILED} failed ==="
[ "$FAILED" -eq 0 ]
