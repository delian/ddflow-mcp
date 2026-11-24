# Adapter family `yamlio`

Port: **YamlIo**, declared in `ddflow/adapters/yamlio.py` and marked `@port`.

`loads(text)` reads YAML into plain data (`None` for an empty document; a tag such as
`!!python/object` is refused: only data is read). `dumps(data)` writes block-style YAML in
insertion order (a tuple is written as a list). Both raise `YamlError`, one error family.

ddflow's own configuration is TOML. YAML appears only where an AGENT's config is YAML: Hermes
registers MCP servers in `config.yaml`, so a lane of such an agent gets a private home with a
YAML file ddflow writes whole (`ddflow/services/lanes/home_config.py`, HR-lane-mcp-inject). A
person's own YAML file (comments and layout to keep) is `ManagedFile`'s job, not this port's.

- **Default adapter:** `YamlLibIo` in the same module, over PyYAML's `safe_load` and `safe_dump`.
  PyYAML is a required dependency but is imported on first use (`importlib.import_module`), never
  at module level, so running ddflow does not load it (`tests/test_import_hygiene.py`). Look it up
  as the module-level `DEFAULT`; do not import `YamlLibIo` at the call site.
- **Fake:** `FakeYamlIo`, over JSON (which is YAML): `dumps` writes a JSON document, `loads` reads
  one; block-style YAML is outside its subset and raises `YamlError`.
- **Conformance cases:** `tests/test_adapter_yamlio.py`.
- **Home:** `ddflow.adapters.yamlio` is the only module that loads `yaml`; because it uses
  `importlib` the architecture census cannot see the family, so
  `tests/test_adapter_yamlio.py::test_no_other_module_imports_pyyaml` is its guard.

The pattern is in [README.md](README.md).
