# Temporary data (`[tmp]`)

ddflow, its gates, ci runs and lanes make scratch data: ci scratch trees and their virtualenvs, the
base-comparison trees, lane launch homes, pytest's base temp. All of it lives in **the project**, in
one folder per lane, and never in the system temp directory unless you opt in.

    <project>/.ddflow/local/tmp/            [tmp].root       git-ignored, mode 0700
        <lane>/                              one folder per lane (the agent id); TMPDIR of its children
        s/<hash>/                            short folders for Unix sockets (see below)
        cache/                               only with [tmp].cache_in_project

## What follows the folder

* ddflow itself: while a command runs (and for every MCP tool call) `tempfile`, `fsio.scratch_dir`,
  `fsio.unused_dir` and `fsio.temp_root` point at it. Nothing is created until a temporary path is
  asked for, and a project that is not adopted (no `.ddflow/`) is left alone.
* Every child ddflow starts: `TMPDIR` and pytest's `PYTEST_DEBUG_TEMPROOT` are set to the lane folder,
  so git and uv write there too. A launched lane gets ITS OWN folder, never the launcher's, whatever
  `[lanes].pass_env` lets through. The exception is the TEST command of a gate or ci run: it keeps the
  `TMPDIR` the caller had unless `[tmp].tests_in_project` is on (below).
* ci scratch clones and their venvs are made in the lane folder of the run that makes them.
* With `[tmp].cache_in_project = true`, `UV_CACHE_DIR` and `XDG_CACHE_HOME` move to `<root>/cache` too
  (off by default: your own caches stay warm and a cold cache needs the network).

## Knobs

| knob | default | meaning |
| --- | --- | --- |
| `tmp.root` | `""` | the folder (empty: `.ddflow/local/tmp`); relative is inside the project, absolute is an explicit opt-in to keep it elsewhere |
| `tmp.allow_system` | `false` | `true` with an empty `root` restores the system temp directory |
| `tmp.max_bytes` | `5368709120` | most bytes one lane folder may hold; a ci run or lane launch past it is refused, naming the largest subfolders |
| `tmp.cache_in_project` | `false` | package caches inside the project too |
| `tmp.tests_in_project` | `false` | the test command of a gate or ci run (pytest's `tmp_path`, xdist workers) makes its temp files in the lane folder too |

Why `tests_in_project` is off for now: a suite whose fixtures build projects or git repositories
assumes its temp directory is outside any git work tree, outside a home directory and beside no
`pyproject.toml`. The project's temp folder is none of those, and ddflow's own suite measured it: 50
failing tests with pytest's base temp in the lane folder (git finding the enclosing repository,
pytest finding the enclosing `pyproject.toml` and root `conftest.py`, paths under `/home` redacted in
the log, long paths cut), 0 with it off. The fixes that make the suite independent of it landed with
this change (`tests/conftest.py`, the root `conftest.py`); turning the knob on by default is the job
of TMP-pytest-retention, which also bounds what pytest keeps.
Four ways, as for every knob:

    ddflow config tmp.root .ddflow/local/tmp          (the file: .ddflow/config.toml; add --local for this machine)
    ddflow_configure set=tmp.max_bytes value=1073741824   (MCP)
    DDFLOW_TMP_ALLOW_SYSTEM=true                      (environment, per run)
    prompt: "keep ddflow's scratch space under 1 GB per lane" -> the agent sets tmp.max_bytes.

## See it

    ddflow work tmp            where this lane's folder is, its size against the cap, its largest subfolders
    (MCP) ddflow_session action=work tmp=true

## Unix sockets

A Unix socket path is at most 107 bytes. `services.tmproot.socket_dir` returns `<root>/s/<hash of the
lane>`, a short per-lane folder, or fails closed with the length it would need: a deep project path
cannot hold a socket, and the remedy is a shorter `[tmp].root` (`ddflow config tmp.root /srv/t`).

## Not here yet

The folder's lifecycle (removed when the lane closes, a failed run's data kept for a bounded time, a
sweep of dead lanes), pytest's "keep the last N runs" with `tests_in_project` on, and moving what is
already in `/tmp` are later tasks (TMP-lane-lifecycle, TMP-pytest-retention, TMP-adopt-existing).
