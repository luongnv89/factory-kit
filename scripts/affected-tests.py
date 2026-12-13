"""scripts/affected-tests.py: run the unittest areas a push or PR touches, and fail closed.

pre-commit exports PRE_COMMIT_FROM_REF and PRE_COMMIT_TO_REF on pre-push and in
the CI guard's --from-ref/--to-ref run. The whole suite (about 5 minutes) runs
when there is no range, the range deletes or renames a file, or it changes code
no test area owns. Otherwise each changed path selects its area:

  tests/<area>/...           -> tests/<area>/
  tests/test_*.py            -> that module
  factory_kit/<area>/...     -> tests/<area>/ and tests/test_<area>*.py

Paths in SKIP may change without selecting a test. Everything else is code.
CI's "Unit tests" job runs the whole suite on every pull request and merge.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

TESTS = Path("tests")
SKIP = re.compile(r"^(docs/|\.github/|assets/)|\.md$")


def git(*args: str) -> list[str]:
    out = subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line]


def run_all(reason: str) -> None:
    print(f"affected-tests: {reason}; running the whole suite.", flush=True)
    os.execvp(sys.executable, [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS)])


def area_tests(area: str) -> set[Path]:
    found = set(TESTS.glob(f"test_{area}*.py"))
    if (TESTS / area).is_dir():
        found.update((TESTS / area).rglob("test_*.py"))
    return found


base = os.environ.get("PRE_COMMIT_FROM_REF", "")
to = git("rev-parse", os.environ.get("PRE_COMMIT_TO_REF") or "HEAD")[0]
if not base or to != git("rev-parse", "HEAD")[0]:
    run_all("no ref range, or a range that is not the checked-out commit")

if [p for p in git("diff", "--name-only", "--no-renames", "--diff-filter=D", base, to) if not SKIP.search(p)]:
    run_all("the range deletes or renames a file")

changed = [p for p in git("diff", "--name-only", "--diff-filter=d", base, to) if not SKIP.search(p)]
if not changed:
    print("affected-tests: only docs, assets or workflows changed; no test to run.")
    sys.exit(0)

selected: set[Path] = set()
for path in map(Path, changed):
    parts = path.parts
    if parts[0] == TESTS.name and len(parts) == 2 and path.name.startswith("test_"):
        selected.add(path)
    elif parts[0] == TESTS.name and len(parts) > 2 and area_tests(parts[1]):
        selected |= area_tests(parts[1])
    elif parts[0] == "factory_kit" and len(parts) > 2 and area_tests(parts[1]):
        selected |= area_tests(parts[1])
    else:
        run_all(f"{path} belongs to no test area")

if not selected:
    run_all("no test module was selected")
modules = sorted(".".join(p.relative_to(TESTS).with_suffix("").parts) for p in selected)
print(f"affected-tests: {len(modules)} modules from {len(changed)} changed files.", flush=True)
env = dict(os.environ)
env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TESTS), env.get("PYTHONPATH")]))
sys.exit(subprocess.call([sys.executable, "-m", "unittest", *modules], env=env))
