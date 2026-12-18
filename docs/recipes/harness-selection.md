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
is present its value must name a supported runtime. The schema currently
supports only `hermes-kanban`, so the useful form today is either the line
above or no `harness` key at all. A null, unknown or unsupported value is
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
