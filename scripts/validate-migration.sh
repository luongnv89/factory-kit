#!/usr/bin/env bash
set -euo pipefail
MODE="check"
case "${1:---check}" in
  -h|--help) echo 'Usage: validate-migration.sh [--check]'; exit 0 ;;
  --check) ;;
  *) echo 'Usage: validate-migration.sh [--check]' >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo 'Expected at most one argument' >&2; exit 2; fi
cd -- "$(dirname -- "$0")/.."
printf '[CHECK] %s: Git and Python 3.14+\n' "$MODE"
git --version
python3 -IBS -c 'import sys; sys.exit(0 if sys.version_info >= (3, 14) else "Python 3.14+ required")'
echo '[CHECK] Migration and verification prerequisites'
for file in factory_kit/cli/commands/init.py factory_kit/config/paths.py docs/recipes/upgrade-repair.md docs/adapters/harness-matrix.md .agents/skills/verify/SKILL.md .agents/skills/verify/feature-map.md; do
  [[ -f "$file" && -r "$file" ]] || { echo "Missing: $file" >&2; exit 1; }
done
echo '[MANUAL] Confirm state ownership, backups, channel permissions and harness admission.'
echo '[MANUAL] Review the upgrade plan and recovery path; run fixture and release checks separately.'
