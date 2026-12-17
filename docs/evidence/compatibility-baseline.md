# Offline compatibility baseline (#210)

2026-12-17, Linux, CPython 3.14.9, base `2265a76` plus the two tests in this change. No production code changed.

- `tests/run/test_status_cli.py`: `test_json_work_reasons_never_carry_canaries` checks redacted JSON. `test_read_only_and_no_recovery` checks text and JSON against a store snapshot and traps recovery and ticks. `test_status_selects_legacy_profile_without_state_dir` reads distinct issues from `~/.hermes/factory-kit` and `~/.hermes/profiles/fk-ops/factory-kit` in one temporary home.
- `tests/test_config_paths.py` covers explicit path overrides. `tests/execution/test_hermes_worker.py` (`TestCollectMapping`) covers done, review, blocked, archived and timeout outcomes. Both `canceled` and `cancelled` must fail immediately even with a success summary. Git uses disposable repositories; the runner scripts GitHub and Hermes responses.

## Results

Serial discovery reached the 300-second limit (exit 124), not a completed result. Running the same discovery set by module finished: 118 modules, 2,965 tests, 2,963 passed, no failures or errors. Two existing `security.test_boundaries` tests skipped because the host lacked an isolation mechanism. This does not establish single-process order independence or verify those host checks.

CLI verification: 4/4 passed. F1: 23 smoke checks. F2: applicable plan, four entry kinds, zero conflicts, unchanged fixture. F3: incompatible manifest rejected (exit 1, `manifest-validation`), only fixture edits present. F4: test guard exited 0 with JSON.

## Reproduce

From a full checkout on Linux with Bash, Git and an installed uv Python 3.14, start a clean shell:

```bash
mkdir -p .verify/tmp
env -i HOME="$(mktemp -d "$PWD/.verify/tmp/home.XXXXXXXX")" \
  PATH="$(dirname "$(uv python find --offline 3.14)"):/usr/bin:/bin" \
  LANG=C.UTF-8 GIT_CONFIG_NOSYSTEM=1 PYTHONPATH=tests bash --noprofile --norc
```

Inside that shell, confirm `python3 --version`, then run `python3 -m unittest discover -s tests` or use the bounded module run below. For CLI verification follow [the verify skill](../../.agents/skills/verify/SKILL.md) in the clean shell, F1 through F4 only. No worker dispatch or service credentials are needed.

```bash
export D=$(mktemp -d "$PWD/.verify/tmp/suite.XXXXXXXX")
python3 - <<'PY' > "$D/modules"
import unittest
loader = unittest.TestLoader()
suite = loader.discover('tests')
assert not loader.errors, loader.errors
def modules(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from modules(item)
        else:
            yield type(item).__module__
print(*sorted(set(modules(suite))), sep='\n')
PY
test -s "$D/modules" && xargs -P 6 -n 1 bash -c '
  mkdir "$D/$1" && HOME="$D/$1" timeout 300 python3 -m unittest "$1" >"$D/$1.log" 2>&1
' _ < "$D/modules"
```

Check the exit status before inspecting `grep -hE '^(Ran |OK|FAILED)' "$D"/*.log` for totals and skips.
