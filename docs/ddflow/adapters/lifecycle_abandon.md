# Adapter family `lifecycle_abandon`

Port: **LifecycleAbandon**, in `ddflow/adapters/lifecycle_abandon.py`. It is the boundary
recovery uses for the existing guarded lifecycle operation, not a second abandonment
controller or a provider/model selection layer.

- **Default adapter:** the same module, which delegates to `ddflow.api.lifecycle.complete`.
- **Fake:** `FakeLifecycleAbandon`, a shipped in-memory implementation with no filesystem or
  lifecycle-API dependency. It supports deterministic outcomes, invocation capture and the
  same deferred-disposal checks.
- **Conformance:** `tests/test_adapter_lifecycle_abandon.py`.

For validated recovery, `abandon(..., verified_state=state)` runs inside the caller's
optimistic event-log append transaction. A successful operation must attach a callable
disposal continuation to that supplied state. `dispose(outcome, state)` is called *after*
the outer transaction, so collection and removal can use fresh event-log locking and see
later writers. Missing or non-callable continuations are always errors, never a clean
outcome. Ordinary abandonment with no validated state preserves the lifecycle command's
ordinary disposal behavior; `dispose(..., None)` does not repeat that work.

The continuation is in-memory Python state, not a JSON callable or remote workflow. No
new configuration, provider, transport or model knob is part of this family.
