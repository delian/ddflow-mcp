# Adapter family `confine`

Port: **Confinement**, declared in `ddflow/adapters/confine.py` and marked `@port`.

`wrap(policy_file, argv)` is the argv that runs `argv` confined by the operating system;
`problem(policy_file)` is why that cannot be done here, found by running a trial child, or "".
A `Policy` names the writable folders, the folders whose existing entries are writable but which
nothing can be created in (hidden entries stay read only), the unreadable paths and the folders
whose hidden entries are unreadable, the TCP ports that can be connected to and a
canary path that must be impossible to create.

- **Default adapter:** `LandlockConfinement` (`ddflow/adapters/confine_exec.py`, Linux x86_64,
  Landlock ABI 4 and seccomp); `DEFAULT` is the shared instance.
- **Fake:** `FakeConfinement` in `ddflow/adapters/fakes/confine.py`: it confines nothing.
- **Conformance cases:** tests/test_adapter_confine.py.
- **Layers:** the port is the adapter layer, the wrapper is its implementation, run as a module of the launcher's tree;
  the policy of a lane is built by `services/lanes/confine.py`.

`contain` is a different port: it chooses how a process tree is torn down and limits no access.

The pattern is in [README.md](README.md).
