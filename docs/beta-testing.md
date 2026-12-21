# Beta testing factory-kit 0.2.0b2

This is the second beta-testing version of factory-kit. It is intended for
careful evaluation, not unattended production use. Install it from PyPI
(`pip install factorykit`) or run it from a source checkout. See the [changelog](../CHANGELOG.md) for the
changes since 0.1.0.

## Prerequisites and tested pins

Use only the versions and configuration in the
[tested support matrix](recipes/support-matrix.md). At a minimum, the tested
recipe uses Python 3.14.7 (standard library only), git 2.55.0, GitHub CLI
2.100.0 with the required scoped login, Hermes 0.21.5 or later, and the
`hermes-kanban` profile worker. The matrix lists the complete tested pins,
permissions and explicit unsupported combinations. Read the
[installation recipe](recipes/installation.md) before setting up a repository.

## Run from a source checkout

Install the package with `pip install factorykit` in a Python 3.14 virtual
environment, or clone the repository and work from its root. From the
checkout, run the setup and driver modules with Python:

```bash
cd /path/to/factory-kit
python3 -m factory_kit.setup --help
python3 -m factory_kit.run --help
```

The tested installation path and its tested prerequisites are documented in
[recipes/installation.md](recipes/installation.md). `hermes plugins install`
is not supported.

## Set up a repository

Use a clean target repository and the reviewed plan/apply/readiness flow from
the [tested installation recipe](recipes/installation.md). The following
commands use its supported module invocation; review the plan before applying
it, and substitute real paths and the operator identity:

```bash
python3 -m factory_kit.setup plan --repo /path/to/project \
    --manifest /path/to/candidate.factory-kit.yml --out plan.json

python3 -m factory_kit.setup apply --repo /path/to/project \
    --plan plan.json --accepted-by <operator> \
    --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json

python3 -m factory_kit.setup readiness --repo /path/to/project \
    --readings /path/to/recorded-readings.json \
    --state ~/.hermes/factory-kit/setup-state.json \
    --registrations ~/.hermes/factory-kit/registrations.json
```

Readiness with recorded readings is a fixture/replay, not a live readiness
claim. Follow the installation recipe for actual operator readings and
verify that it reports `verdict: ready` and `dispatch: allowed` before
running the driver. A refused plan or not-ready result is a stop, not a
reason to bypass a check.

## One watch pass

After live setup has enabled the registration and the required Hermes/GitHub
integrations are configured, run one bounded pass from the checkout:

```bash
python3 -m factory_kit.run watch --repo /path/to/project \
    --interval 1 --max-passes 1
```

This is the `factory-run watch` command invoked as a module from the source
checkout. It performs one driver pass and exits; it does not promise that work
will be found or completed. Inspect the reported outcome. Do not run a second
driver while another holds the repository's run lock. See
[recipes/operations.md](recipes/operations.md) for tested operational and
recovery guidance.

`watch` is for this kind of foreground check. The supported live driver is
`python3 -m factory_kit.run tick` run by a `hermes cron` job through
`tools/hermes/factory-kit-tick.sh`; see
[Live cadence](recipes/operations.md#live-cadence--hermes-cron-runs-tick-72)
for setup, the script timeout, inspection and removal, and
[recipes/live-driver.md](recipes/live-driver.md) for the driver end to end,
including operator-CLI approvals. Pause that job
before a manual `watch` pass, or one of them exits
`driver-already-running`.

To see where work stands without driving it, run:

```bash
python3 -m factory_kit.run status --repo /path/to/project
```

It prints plain text grouped by flow stage, in the declared flow's order. For
each work item it shows its age in that stage, its attempts against
`limits.implementation_attempts`, its last event and its state reason, then
lists stuck items: parked or quarantined work, an expired approval request,
checks still pending past the driver's grace window, and active work with no
event for longer than `evidence.observation_freshness_minutes`. When the
remote is not freshly reconciled, the first line is the driver's pause line.
`--json` prints the same view plus the per-work blocks under `work`. Status
is read-only: it writes nothing and never runs recovery, so it is safe beside
a running `watch`.

## Telegram notifications (optional)

The driver can push operator notices to Telegram through Hermes. It is
optional: without an allowlisted chat nothing is sent and no outbox row is
written; the alert itself is still recorded. Approval never moves to Telegram. Every
approve or reject still goes through the operator CLI; chat replies are not
read.

Set it up:

1. Configure the Hermes Telegram adapter. factory-kit never reads, stores or passes the bot token:
   it runs `hermes send`, which uses the credentials Hermes already holds.
2. Find the numeric chat ID:

   ```bash
   hermes send --list telegram
   ```

3. Add that numeric ID to `authorization.telegram_chats` in the manifest,
   for example `telegram_chats: [-1001234567890]`. Only numeric IDs are
   accepted; a username is never a destination.
4. Authorize the change. `authorization` is part of the policy digest, so
   editing `telegram_chats` moves it: pending approval requests lapse
   (`stale-config`), active work parks `policy-change-unauthorized`, and
   the registration needs re-authorizing with `setup upgrade`,
   `setup migrate --accepted-by` and `setup readiness`. See
   [What a policy digest change does](recipes/operations.md#flow-gates--approve-reject-and-digest-changes-89).

What is sent, to every allowlisted chat:

- **One message per approval request.** It names the repository and PR,
  the PR link, a short summary, the full head SHA, the required checks and
  their conclusions, the preview URL (or `no preview`), the review verdict
  and open findings (ID, severity, category and location only), the expiry,
  and the exact `python3 -m factory_kit.run approve` and `reject` commands.
  A fresh request (after a re-smoke, for example) is a new message.
- **One message per park**, with the park reason, its detail and the next
  action, ending with the exact `run retry` and `run status` commands.
  Every `tick` sweeps parked work, whichever service parked it, but only
  parks from the last 24 hours (`PARK_NOTICE_WINDOW_S`), so allowlisting
  a chat does not page every older park.
- Work-scoped recovery alerts such as `termination-uncertain`, once per
  alert.

Bodies are scrubbed before they are stored or sent: credential-shaped
strings and Telegram bot tokens become `<redacted>`, Hermes attachment
directives (`MEDIA:`, `[[…]]`) are broken so a message can never attach a
local file, and a body is capped below Telegram's 4096-character limit.

Delivery and retries. Each notice is committed to the durable outbox
before it is sent, one row per chat, so a repeat or a restarted driver
never sends a second copy. A failed send is retried 3 times over at least
60 seconds; every `tick` drains the due retries first. After the last
retry the row settles `failed` and a `notification-failed` alert keeps it
visible locally.

Refusals. A destination that is not an allowlisted numeric chat is
refused before any send, never stored as an outbox row, and recorded as a
`notification-denied` alert with the reason.

## Known limitations

- PyPI (`pip install factorykit`) and the source checkout are the supported
  distribution paths. There is no `hermes plugins install`.
- Support is limited to the tested pins and the `hermes-kanban` worker path
  in the support matrix. Unlisted combinations are unsupported.
- The lane is single-task by contract; concurrent multi-project execution,
  autonomous merge, production deployment and package publication are not
  supported.
- The no-preview contract does not provide a preview deployment.
- The repository has no selected LICENSE. Do not redistribute or reuse the
  code externally unless and until the owner publishes licensing terms.
- This beta is not a claim of external-pilot validation or production
  readiness; use the tested recipes and review every proposed operation.

## Report feedback

Report reproducible bugs and beta feedback as GitHub issues in the
[luongnv89/factory-kit repository](https://github.com/luongnv89/factory-kit/issues).
Include the version (`0.2.0b2`), relevant command, expected and observed
behavior, and redacted logs. Do not include credentials, tokens, or private
repository data.
