#!/usr/bin/env bash
# factory-kit reconciliation tick for a `hermes cron --no-agent` job (#72).
#
# Hermes runs a --no-agent script with no arguments and delivers its
# stdout verbatim, so this script writes nothing to stdout: the tick's
# output and a start/exit record go to the log file. On a non-zero exit
# one line naming the code and the log goes to stderr, which Hermes
# records with the failed run. The tick's exit code passes through
# (1 for driver-already-running when another driver holds the run lock).
#
# Settings come from the environment Hermes passes; factory-kit-tick.env
# next to this script, when present, is sourced and sets or overrides them:
#
#   FACTORY_KIT_CHECKOUT   factory-kit source checkout to run from (required)
#   FACTORY_KIT_REPO       project repository to drive (required)
#   FACTORY_KIT_PYTHON     interpreter (default: python3 on PATH)
#   FACTORY_KIT_PATH       PATH for the tick: python3, git, gh, hermes, ...
#                          (default: the PATH Hermes passes)
#   FACTORY_KIT_STATE_DIR  --state-dir for the driver (optional)
#   FACTORY_KIT_PROFILE    --profile for the driver (optional)
#   FACTORY_KIT_TICK_LOG   log file (default: ~/.hermes/logs/factory-kit-tick.log)
#
# Exit codes: the tick's own, or 2 when a required setting is missing
# and 4 when the checkout or the log cannot be used.

set -u

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [ -f "$here/factory-kit-tick.env" ]; then
    # shellcheck source=/dev/null
    . "$here/factory-kit-tick.env"
fi

log=${FACTORY_KIT_TICK_LOG:-$HOME/.hermes/logs/factory-kit-tick.log}

stamp() { date -u +%Y-%m-%dT%H:%M:%SZ; }

fail() {
    # $1 exit code, $2 message — stderr only, never stdout.
    printf 'factory-kit-tick: %s\n' "$2" >&2
    exit "$1"
}

missing=""
[ -n "${FACTORY_KIT_CHECKOUT:-}" ] || missing="$missing FACTORY_KIT_CHECKOUT"
[ -n "${FACTORY_KIT_REPO:-}" ] || missing="$missing FACTORY_KIT_REPO"
if [ -n "$missing" ]; then
    fail 2 "missing setting:$missing (set it in $here/factory-kit-tick.env)"
fi

mkdir -p -- "$(dirname -- "$log")" 2>/dev/null
if ! { exec 3>>"$log"; } 2>/dev/null; then
    fail 4 "cannot write the log $log (set FACTORY_KIT_TICK_LOG)"
fi
# fd 4 keeps the stderr Hermes reads, for the one-line failure notice.
exec 4>&2 1>&3 2>&3 3>&-

if [ -n "${FACTORY_KIT_PATH:-}" ]; then
    PATH=$FACTORY_KIT_PATH
    export PATH
fi

if ! cd -- "$FACTORY_KIT_CHECKOUT"; then
    printf '[%s] factory-kit-tick: checkout %s is not usable\n' \
        "$(stamp)" "$FACTORY_KIT_CHECKOUT"
    printf 'factory-kit-tick: checkout %s is not usable (see %s)\n' \
        "$FACTORY_KIT_CHECKOUT" "$log" >&4
    exit 4
fi

# --state-dir and --profile are options of the top-level parser, so they
# go before the subcommand.
global=()
if [ -n "${FACTORY_KIT_STATE_DIR:-}" ]; then
    global+=(--state-dir "$FACTORY_KIT_STATE_DIR")
fi
if [ -n "${FACTORY_KIT_PROFILE:-}" ]; then
    global+=(--profile "$FACTORY_KIT_PROFILE")
fi

printf '[%s] factory-kit-tick: start repo=%s\n' "$(stamp)" "$FACTORY_KIT_REPO"
rc=0
"${FACTORY_KIT_PYTHON:-python3}" -m factory_kit.run \
    ${global[@]+"${global[@]}"} tick --repo "$FACTORY_KIT_REPO" 4>&- || rc=$?
printf '[%s] factory-kit-tick: exit %s\n' "$(stamp)" "$rc"
if [ "$rc" -ne 0 ]; then
    printf 'factory-kit-tick: tick exited %s (see %s)\n' "$rc" "$log" >&4
fi
exit "$rc"
