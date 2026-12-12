"""scripts/related-tests.py: run the unittest modules related to the files pre-commit passes.

pre-commit passes the staged files on commit, and the PR diff's files in the CI
guard's --from-ref/--to-ref run. A changed test file runs itself. A changed
module factory_kit/<area>/<name>.py runs test_<name>.py and test_<area>_<name>.py
anywhere under the test directory (an __init__.py or __main__.py counts as
<area>). Nothing related exits 0, because the push stage is the gate.

Test modules are imported the way `unittest discover -s tests` imports them:
the test directory is the top level, so tests/run/test_flow.py is run.test_flow.
"""

import os
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
tests = Path("tests")
if args[:1] == ["--tests"]:
    tests, args = Path(args[1]), args[2:]
if not tests.is_dir():
    sys.exit(f"related-tests: {tests} not found; pass --tests <the test directory>")

selected: set[Path] = set()
for f in map(Path, args):
    if f.suffix != ".py":
        continue
    if tests in f.parents:
        if f.name.startswith("test_"):
            selected.add(f)
        continue  # a test helper: the push stage runs its area
    stem = f.parent.name if f.stem in ("__init__", "__main__") else f.stem
    names = {f"test_{stem}.py", f"test_{f.parent.name}_{stem}.py"}
    for name in names:
        selected.update(tests.rglob(name))

if not selected:
    print("related-tests: no unittest module matches these files; pre-push runs the affected areas.")
    sys.exit(0)

modules = sorted(".".join(p.relative_to(tests).with_suffix("").parts) for p in selected)
env = dict(os.environ)
env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(tests), env.get("PYTHONPATH")]))
code = subprocess.call([sys.executable, "-m", "unittest", *modules], env=env)
sys.exit(0 if code == 5 else code)  # 5: the selected modules held no test
