# Harness selection

`runtime.name` is the default harness registration every role uses. A role
may override it explicitly:

```yaml
runtime:
  name: hermes-kanban
  roles:
    implementation:
      model: "<implementation model>"
      harness: hermes-kanban
```

The key is optional. When it is absent the role uses `runtime.name`; when it
is present its value must name a supported runtime. The schema supports
`hermes-kanban` and `vibe`, but the live driver registers only the
`runtime.name` adapter, so the useful form today is a `harness` equal to
`runtime.name` or no `harness` key at all; any other value refuses with
`unsupported-harness`. A null, unknown or unsupported value is
rejected, and the pre-dispatch gate repeats that fail-closed check for the
effective config, including optional roles such as `triage` and `planning`.

Registration is admission: the driver composes one lifecycle adapter with
the exact optional providers it will use. Every selected role must resolve to
the same adapter instance, but the capability providers are mapped by role:
the review role supplies `results.result_for`, the implementation role
supplies `cleanup.cleanup_workspace`, and the triage role supplies the triage
session/cancellation seam when the triage stage or role is configured. The
composed `HarnessRegistration` is therefore a capability mapping, not
permission to dispatch several workers. Discovery is only a safe read of a
registration's name and declared capabilities. It does not instantiate,
probe, call or inspect a worker, and a method merely existing on an adapter
is not a capability. A role whose selected registration is missing or lacks
a required capability fails before dispatch; there is no fallback to the
default harness. When a role is absent, the default registration is selected
and must itself provide the required seam.

## Remote execution boundary

A registration may declare ``remote=True`` when its adapter would execute
beyond the local process boundary — a hosted API session rather than a
local CLI. Remote registrations are refused by default: resolution and
discovery fail closed unless the exact ``(role, registration-name)`` pair
was passed to the registry as trusted constructor input:

```python
registry = HarnessRegistry(
    effective_runtime,
    registrations,
    remote_opt_ins=frozenset({("review", "devin-cloud-api")}),
)
```

The opt-in set is validated once at construction, stored immutably, and
never read from the runtime mapping or any other runtime state — a YAML
key or role spec claiming consent has no effect. The role-less default
(``runtime.name`` itself) is always refused when remote, even if a role
using that same registration is opted in. A non-boolean ``remote`` value
invalidates the registration outright. Consent is per exact pair: opting
in ``("implementation", "x")`` does not consent ``("review", "x")``, and
consenting one registration name never transfers to a different provider
selected for the same role.

Today nothing changes: the schema supports only the local `hermes-kanban`
and `vibe` runtimes,
the driver registers no remote adapter, and no opt-in is ever passed —
so any remote registration would fail closed. In a mixed offline
evaluation the local implementation role keeps dispatching to the local
harness while an explicitly consented review role could resolve to a
remote registration, each role failing independently when its own pair
is absent. This differs from the single live-driver rule above, where
every selected role must resolve to the same adapter instance: that
sameness rule governs the live `hermes-kanban` and `vibe` lanes only, and
admitting any remote or further harness still requires the owner act in
`docs/decisions/f13-admission.md`. No automatic change, credential or
provider is introduced. The assessed and candidate harnesses are
compared in [harness-matrix.md](../adapters/harness-matrix.md).

## Workspace ownership

Local fixtures run offline at the original detached commit. The Hermes
adapter uses `fk/issue-<number>-g<generation>` and accepts descendants of
the pinned base for implementation and review. Restarting the controller
does not move that base. The worker port and fixture do not load the
adapter; older imports of `HermesKanbanWorker` still work.

The shared lifecycle writes a sibling `.<workspace>.factory-kit.json`
record and a matching `factory-kit.json` inside Git's private worktree
directory. A missing or mismatched record, including a legacy checkout
without a binding, prevents reuse. Inspect the checkout and preserve any
work before reconciling manually; do not copy bindings to new worktrees.
After a confirmed merge the driver calls
`cleanup_workspace(path, work=work, head=verified_head)`. Cleanup refuses
an unexpected owner, repository, registration, branch, base or head and
leaves dirty worktrees in place.
