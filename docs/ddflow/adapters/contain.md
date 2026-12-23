# Adapter family `contain`

Port: **Containment**, declared in `ddflow/adapters/contain.py` and marked `@port`.

`facts()` says which containment tiers this host offers, read-only (nothing is started, signalled
or written): `systemd_user` (tier 3, a transient user scope), `cgroup_delegated` (tier 2, our
own cgroup with `cgroup.kill`), `subreaper` (tier 1) and `process_group` (tier 0, the process
group plus an owner watcher). The same module holds the pure `decide(facts, lifetime, floor)`:
for a lifetime (`ephemeral`, `durable`, `shared-daemon`) it names the tier, whether the run is
torn down with its owner, whether it gets a unit of its own and, when `[procs].containment_floor`
cannot be met, a refusal that names the tier the host has. A durable process is never contained.

- **Default adapter:** `SystemContainment` (`PATH`, `$XDG_RUNTIME_DIR/systemd/private`, `/proc/self/cgroup`,
  `/sys/fs/cgroup`); `DEFAULT` is the shared instance. An unreadable fact is False.
- **Fake:** `FakeContainment` in `ddflow/adapters/fakes/contain.py`: the facts it is given.
- **Conformance cases:** tests/test_adapter_contain.py.
- **Layers:** the port and `decide` are the adapter layer; the report is `ddflow procs`
  (`ddflow/api/procs.py`). Spawn sites that act on a decision are the dependent tasks of
  P-proc-containment; this port only decides.

The pattern is in [README.md](README.md).
