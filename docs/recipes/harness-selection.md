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

Registration is admission: the driver binds the admitted adapter and the
exact optional seams it will use — result re-read and workspace cleanup for
implementation/review, triage for the triage role — in a
`HarnessRegistration`. Discovery is only a safe read of that registration's
name and declared capabilities. It does not instantiate, probe, call or
inspect a worker, and a method merely existing on an adapter is not a
capability. A role whose selected registration is missing or lacks a
required capability fails before dispatch; there is no fallback to the
default harness.
