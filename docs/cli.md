# The factorykit command line: exit codes

Every `factorykit` command (run as `factorykit` or `python3 -m
factory_kit`) exits with a code from one table. A script can branch on
the code alone; the `error:` and `hint:` lines on stderr say what
went wrong and how to fix it.

| Code | Name | Meaning |
|-----:|------|---------|
| 0 | ok | The command ran and the answer is yes. |
| 1 | no | The answer is no: refused, not ready, a guard failed. |
| 2 | usage | The command line is wrong: an unknown flag, a missing required flag, a bad flag value. argparse prints the usage. |
| 3 | input error | A value the user gave is bad: a missing or bad repository, a bad `FACTORYKIT_*` variable, a missing or invalid `.factory-kit.yml`, bad setup state. |
| 4 | unable | The command could not run to an answer: a tool or the network failed, or an unexpected exception (crash). |
| 130 | interrupted | Ctrl+C. |

`--help` and `--version` exit 0. The names are
`factory_kit.cli.exitcodes.ExitCode`.

## Errors on stderr

An exit of 3, 4 or 130 prints an `error:` line on stderr, and for 3
and 4 usually a `hint:` line. The failure itself prints nothing on
stdout, but `run watch` keeps the lines of the passes it finished
before the failure. A crash prints the
exception's type and message with the hint `re-run with -v for the
traceback`; with `-v` the traceback is printed too. Under `--format
json` the lines carry no color codes.

## The repository

`--repo` resolves as the flag, then `FACTORYKIT_REPO`, then the working
directory. Under `run`, `setup` and `guard`, a repository that does not
exist or is not a directory exits 3 before the command does anything:
no lock is taken, no state is written. The `error:` line names where
the value came from:

```text
✗ error: --repo /path/to/repo is not a directory
hint: pass --repo <the repository root>
```

`factorykit status` also exits 3 for such a repository, because it
cannot read the manifest there. `factorykit doctor` reports it as a
`manifest` warning and exits 1 only when another check fails.

## Per command

### `factorykit run`

- 3: `--repo` is not a directory, or the repository has no valid
  `.factory-kit.yml` (`manifest-missing`, `manifest-invalid`,
  `manifest-unreadable`), or a cached `flow.extends` base is missing or
  changed. `run` launched without `--repo` from a directory that is
  not the repository stops this way.
- 4: the GitHub identity could not be read (`identity-unreadable`), or
  a crash.
- 1: every other refusal (`registration-not-enabled`,
  `identity-mismatch`, `missing-worker-profile`,
  `driver-already-running`), or an operator decision that was denied.
- 130: Ctrl+C, including between `run watch` passes.

### `factorykit setup`

- 3: `apply`, `readiness`, `remove`, `migrate`, `repair` and `rollback`
  write to the repository or the setup state, so they never take the
  repository from the working directory. Without `--repo` or
  `FACTORYKIT_REPO` they exit 3 before anything runs:

  ```text
  ✗ error: factorykit setup repair needs the repository
  hint: pass --repo <the repository root> or set FACTORYKIT_REPO
  ```

  A `--repo` that is not a directory exits 3 for every setup command
  that reads it (`status` reads it only when it was given). The cores
  also exit 3 for an unreadable plan file, an invalid manifest or bad
  setup state.
- 1: the plan is not appliable, readiness is not ready, an accepted plan
  was refused.
- 4: inspection failed or readings could not be read, or a crash.
- 130: Ctrl+C.

### `factorykit guard`

The test guard's own exit code passes through unchanged:

- 0: passed, or failed with an authorized override.
- 1: findings and no override.
- 2: a usage error, including the `--pr` co-flags.
- 3: the base revision has no valid `.factory-kit.yml`, or `--repo` is
  not a directory.
- 4: a git command failed (for example, the working directory is not a
  git repository and no `--repo` was given), or a crash.
- 130: Ctrl+C. The working directory is restored.

## The old entry points

`python3 -m factory_kit.run`, `python3 -m factory_kit.setup` and
`python3 -m factory_kit.verification.testguard` keep their own exit
codes. In particular, every driver refusal under `python3 -m
factory_kit.run` exits 1.
