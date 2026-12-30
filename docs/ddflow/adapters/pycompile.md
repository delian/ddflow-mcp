# Adapter family `pycompile`

Port: **PyCompiler**, declared in `ddflow/adapters/pycompile.py` and marked `@port`.

Precompiles modules, with hash-checked pycs, into another interpreter's private bytecode cache
(`PYTHONPYCACHEPREFIX`). A command gate uses it so its processes do not compile every import again.
A compiled file is for one Python version: the result names it (`tag`), and `held` counts what a
prefix has for each. The tests of a `ddflow ci run` fill the ci gate's cache themselves, as their
Python is known only once they run; the run record's `conditions.pycache_files` says for which
versions it held files.

- **Default adapter:** `ddflow.adapters.pycompile.DEFAULT` (one child of the target interpreter).
- **Fake:** `FakePyCompiler`, no process: a module exists when `cwd` holds its file or package.
- **Conformance cases:** tests/test_adapter_pycompile.py.

The pattern is in [README.md](README.md).
