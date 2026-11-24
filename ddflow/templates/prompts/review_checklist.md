Architecture checklist (project rule r-hexagonal-clean-architecture, which extends r-adapters).
Check the diff for each item. A finding on one of them is CONFIRMED unless the code sits behind a
port (ddflow/adapters), implemented in an adapter or in ddflow/infra:

1. An import of os, socket, subprocess, tempfile or a third-party package outside ddflow/adapters
   and ddflow/infra.
2. datetime.now, time.time or os.environ (also random, uuid) in ddflow/services or ddflow/core: a
   clock, the environment and ids come through a port.
3. A new port without its fake (adapters/fakes), its conformance test and its docs page.
4. A task or feature body that needs IO, a clock, the environment, a process, the network, git, a
   store or a library and has no "Ports and adapters" paragraph (the ports it reuses, the new ones,
   the layer of each new piece).
5. A dependency that points outward: the core importing an adapter, a service importing a surface.

Report each violation as a finding with its file:line and cite r-hexagonal-clean-architecture.
