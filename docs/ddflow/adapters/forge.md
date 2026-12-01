# Adapter family `forge`

Port: **Forge**, declared in `ddflow/adapters/forge.py` and marked `@port`.

A forge reached through its CLI, holding no token and speaking no HTTP. Multi-adapter: GitHub and GitLab, keyed by `name` in a `Registry[Forge]`.

- **Default adapter:** `ddflow.infra.forge` today.
- **Fake:** none yet (baseline `tests/guard_baselines/ports_without_fake/Forge.txt`)
- **Conformance cases:** none yet (they arrive with the fake).

The pattern is in [README.md](README.md).

`base_queued(base)` says whether a merge into `base` only enqueues (GitHub merge queue, GitLab merge trains): True, False, or None when the forge could not be asked, never read as "no". ddflow uses it before it asks a forge to merge onto a red base. The fake keeps the answer in `queued_bases`.
