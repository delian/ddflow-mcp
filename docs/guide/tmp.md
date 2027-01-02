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
  `TMPDIR` the caller had only when `[tmp].tests_in_project` is turned off (below).
* ci scratch clones and their venvs are made in the lane folder of the run that makes them.
* With `[tmp].cache_in_project` (on), `UV_CACHE_DIR` and `XDG_CACHE_HOME` move to `<root>/cache` too. That
  folder is bounded by `[tmp].cache_max_bytes`: past it, it is emptied before the next ci run or lane
  launch (a cache is regenerable, so it is never a reason to refuse work; the next run is cold once).

## Knobs

| knob | default | meaning |
| --- | --- | --- |
| `tmp.root` | `""` | the folder (empty: `.ddflow/local/tmp`); relative is inside the project, absolute is an explicit opt-in to keep it elsewhere |
| `tmp.allow_system` | `false` | `true` with an empty `root` restores the system temp directory |
| `tmp.max_bytes` | `5368709120` | most bytes one lane folder may hold; a ci run or lane launch past it is refused, naming the largest subfolders |
| `tmp.cache_in_project` | `true` | package caches (`UV_CACHE_DIR`, `XDG_CACHE_HOME`) inside the project too |
| `tmp.cache_max_bytes` | `10737418240` | most bytes `<root>/cache` may hold before it is emptied |
| `tmp.tests_in_project` | `true` | the test command of a gate or ci run (pytest's `tmp_path`, xdist workers) makes its temp files in the lane folder |
| `tmp.pytest_keep` | `1` | pytest run directories that stay after a run, newest first (a green run's is always removed at once; 0 removes a red run's too) |
| `tmp.keep_failed_hours` | `24` | hours a red run's directory is kept, within those slots |
| `tmp.spill_env` | `[]` | extra variables a lane child gets set to its lane folder, for a harness that spills tool output through its own variable |
| `tmp.spill_unrelocatable` | `[]` | harness ids known to spill outside the lane folder; a lane for one launches with a "not isolated" note |
| `tmp.spill_globs` | `["*tool-output*"]` | spill file and folder names in the lane folder that `spill_max_bytes` bounds |
| `tmp.spill_max_bytes` | `1073741824` | most bytes of spill files per lane; the oldest go at the next launch, ci or gate run |

## What a test run leaves

Pytest's base temp is `<lane>/pytest-of-<user>/pytest-<N>`. When a run ends, `tests/conftest.py` prints one line,

    tmp: pytest-12 holds 38.4 MiB in 4120 files (green, removed)

removes a green run's directory at once, and keeps a red run's within `pytest_keep` and
`keep_failed_hours` (the older run directories go; only `pytest-<N>` folders below the project's temp
root are ever touched, a base temp in the system temp is only measured). A lane folder is also bounded
as a whole by `max_bytes`.

The suite holds up with its temp folder inside the project because it no longer assumes otherwise:
git's upward search stops at the temp root (`GIT_CEILING_DIRECTORIES`, set by `tests/conftest.py`;
`ddflow onboard` honours it too), a pytest nested in a fixture does not load the project's root
`conftest.py` (the root `conftest.py` skips the real-repository watcher below `.ddflow/`), the scratch
`HOME` of the suite is one folder up so a Unix socket path stays short, and the tests that compared
paths now allow for the log redacting a path under a home directory.

Four ways, as for every knob:

    ddflow config tmp.root .ddflow/local/tmp          (the file: .ddflow/config.toml; add --local for this machine)
    ddflow_configure set=tmp.max_bytes value=1073741824   (MCP)
    DDFLOW_TMP_ALLOW_SYSTEM=true                      (environment, per run)
    prompt: "keep ddflow's scratch space under 1 GB per lane" -> the agent sets tmp.max_bytes.

## See it

    ddflow work tmp            where this lane's folder is, its size against the cap, its largest subfolders
    (MCP) ddflow_session action=work tmp=true

## What ended lanes left

A lane cleans its own folder. What an ended lane left stays until someone asks:

    ddflow cleanup --tmp            list it: per lane what may go and its size, and what stays and why
    ddflow cleanup --tmp --apply    remove it
    ddflow cleanup --tmp --item <lane folder> [--apply]    the same for one folder
    (MCP) ddflow_cleanup tmp=true apply=true

* **What may go** is what `ddflow work tmp --clean` would remove in the lane's own folder: a pytest run whose
  owner process is gone, a ci scratch tree whose owner is gone, and a run without an owner marker in which
  nothing changed for `keep_failed_hours`; such a run stays, too, when the look through it meets a file of another
  user, which the list names. A run whose owner is gone is not looked through, so there it is not noticed. Every other
  file of the lane stays.
* **Only ended lanes.** A lane counts as live while it holds a lease, runs, has a process working in its folder,
  is named in the command of one, or wrote to the event log within `keep_failed_hours`; so does your own. This is
  asked again right before each removal. When it cannot be told, nothing more is removed, the list says why and the
  exit code is 2. Not seen: a process that hides its working directory (ssh-agent does) and names no lane folder.
* **Moved first, then judged.** A run is renamed to `ddflow-held.<id>` in its lane's folder, so that nobody reaches it,
  and looked through once more; then its lane is asked about again. If it changed after all, or its lane lives, it
  goes back to its place, else it becomes `ddflow-gone.<id>` and is deleted. A held one that an interrupted pass left
  is judged like any run by the next. What remains: a lane that resumes in the instant after that last question loses
  an old run that has no owner and did not change, and a process that keeps a file of the run open can still write it.
* **It ends.** The list takes at most about `[lease].acquire_timeout_s`; a run there was no time to look through
  stays and is named, a size there was no time to count is "at least". A removal pass starts nothing new after
  `[ci].timeout_s`. Run it again to go on; a pass that was cut short leaves nothing in doubt.
* The list shows the `[output].max_rows` largest lanes; its sums are of all of them.
* Links are never followed, and the system temp directory is never swept.

Plain `ddflow cleanup --apply` removes no test run. A dead ci scratch tree that git still has registered as a worktree
is on its own list too (class `scratch`), and it prunes that one, wherever it is.

## Unix sockets

A Unix socket path is at most 107 bytes. `services.tmproot.socket_dir` returns `<root>/s/<hash of the
lane>`, a short per-lane folder, or fails closed with the length it would need: a deep project path
cannot hold a socket, and the remedy is a shorter `[tmp].root` (`ddflow config tmp.root /srv/t`).

## Not here yet

The folder's lifecycle (removed when the lane closes, a failed run's data kept for a bounded time) and moving what is already in `/tmp` are later tasks (TMP-lane-lifecycle,
TMP-adopt-existing).

## The pre-push hook

`scripts/ci/pre-push` runs the pre-push checks in a scratch worktree of the pushed commit. Its worktree and the
checks' temp data (`TMPDIR`, pytest's `PYTEST_DEBUG_TEMPROOT`) live in the lane folder `prepush` of the project
temp root (`<project>/.ddflow/local/tmp/prepush/`, or under `[tmp].root`), never in `/tmp`: the system temp
directory only when `[tmp].allow_system` is on. The scratch tree is a detached `ddflow-prepush.*` directory
there, which ddflow's foreign-launch guard knows as its own, and the root is git-ignored, so the pushing
checkout never shows it. The hook's own run folder `ddflow-prepush-run.*` (pytest's basetemp included) is removed when the hook ends, whatever the
result: the hook's own output and `ddflow ci record` are the record of a red run. `tests/test_prepush.py` pins this and that no script under `scripts/ci/` (bar the
compatibility matrix's deliberately neutral build directory) or `.pre-commit-config.yaml` names `/tmp`.
