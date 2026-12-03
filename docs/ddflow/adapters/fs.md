# Adapter family `fs`

Port: **Fs**, declared in `ddflow/adapters/fs.py` and marked `@port`.

Path operations on a file tree: `copy_file`, `copy_tree`, `move`, `rmtree` and `replace_path` (atomic rename). Atomic text writes, temporary files and locks stay in the `Fsio` family (`ddflow.infra.fsio`), which calls this adapter; callers import `copy_file`, `copy_tree`, `move` and `rmtree` from `ddflow.infra.fsio`, never `shutil`.

- **Default adapter:** `LocalFs` in `ddflow.adapters.fs`; `DEFAULT` is the shared instance (the one place `shutil` is imported once the sweep is done).
- **Fake:** `FakeFs` in `ddflow/adapters/fakes/fs.py`: in-memory files and directories, records every call in `calls`.
- **Conformance cases:** tests/test_adapter_fs.py.
- **Ratchet:** the `fsio-home` import contract forbids `shutil` outside `ddflow.adapters.fs`; the sites that still import it are one baseline file each in tests/guard_baselines/importlinter-fsio-home/ and only shrink (AU-fs-sweep migrates them). `os.replace` is counted by the existing `os_replace` guard.

The pattern is in [README.md](README.md).
- **Module helpers:** `which`, `is_executable_file` and `scan_files(root, suffix, limit)` (a bounded walk returning `{relative path: (mtime_ns, size)}`; the stale-code look of `surfaces.mcp_codeskew` reads the tree through it).

Bounded regular-file reading uses `read_regular_file_nofollow` / `file_generation` in the same adapter, not an `os` import in a service or an unrelated filesystem helper. The reader checks the verified parent and current descriptor identity and opens only regular files. Its default behavior for errors or races remains a non-match (`None`). Passing `strict=True` propagates read errors and rejects non-regular or changing files; passing `max_bytes` reads only that validated prefix (the default reads the whole file). The latter is a bounded transport read, not a claim that it represents a whole-file generation. `file_generation` returns `(mtime_ns, size, ctime_ns)` and `(-1, -1, -1)` when metadata cannot be read; that cache metadata does not itself grant approval ownership. `tests/test_fs_read_nofollow.py` covers these semantics, FIFOs, symlinks, and the bounded SQLite signature probe.
