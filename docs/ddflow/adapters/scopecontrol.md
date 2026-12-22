# Adapter family `scopecontrol`

Port: **ScopeControl**, declared in `ddflow/adapters/scopecontrol.py` and marked `@port`.

Stop one transient systemd USER scope that ddflow started (`stop(unit)`): `systemctl --user stop
<unit>.scope`, which ends every member of the cgroup, including a child that left the process
group. The caller (the suite's `ScopePlan`, see `docs/guide/procs.md`) decides WHICH unit; this
port refuses any name that does not start with a ddflow prefix (`ddflow-ci-`, `ddflow-job-`) or
holds a character outside `[A-Za-z0-9_.-]`, so it can never be pointed at another service.

- **Default adapter:** `SystemScopeControl`; `DEFAULT` is the shared instance. A host with no user
  manager answers False, never an error.
- **Fake:** `FakeScopeControl` in `ddflow/adapters/fakes/scopecontrol.py`: records the names it
  was asked to stop, stops nothing.
- **Conformance cases:** tests/test_adapter_scopecontrol.py (the real adapter runs against a stub
  `systemctl` first on PATH).

The pattern is in [README.md](README.md).
