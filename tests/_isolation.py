"""Keep the suite off the REAL repository (B1d82c6b76f).

Loaded as a plugin by the root ``conftest.py``, before any test module imports.

Root cause. A suite run from a git hook (the gate runs `ci` / `unit_tests` from one) inherits
``GIT_DIR`` and ``GIT_INDEX_FILE``, and git lets those override ``-C``. Every fixture that
does ``git init`` / ``git -C tmp config user.name Test`` / ``git -C tmp commit`` then acted
on the repository running the gate: its ``.git/config`` got a stray identity, ``git init
--bare`` set ``core.bare = true`` in it, and "Test init" commits and a staged one-line
README.md landed on the item's branch. So, before anything runs:

* every variable that makes git ignore the directory it is told to work in is removed from
  ``os.environ`` (``REPO_VARS``),
* ``HOME``, ``XDG_CONFIG_HOME``, ``GIT_CONFIG_GLOBAL`` and ``GIT_CONFIG_SYSTEM`` point at a
  scratch directory, so no test reads or writes the developer's own git configuration, and
* the ddflow settings of the shell that started the run (``setting_vars``) are removed: a test sees
  the defaults and what it sets itself (B984c33039d).

And a guard fails the run, naming the test module, if the real repository's ``.git/config``,
``core.bare`` or tracked-file status changed anyway.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

import pytest

#: Variables that redirect git away from the directory it was told to use.
REPO_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_QUARANTINE_PATH",
    "GIT_INTERNAL_SUPER_PREFIX",
    "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS",
)

#: The caller's git identity (a lane is launched with it): it beats the `git config` a fixture
#: writes, so a test would commit as the lane (B478d776cc1).
IDENTITY_VARS = tuple(
    f"GIT_{who}_{what}" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL", "DATE")
)

#: Sections whose variables stay: `[tmp]` says where the run may put its files, and `[gate.<id>]`
#: holds tables, which no variable sets.
KEPT_SECTIONS = ("tmp", "gate")

#: What the scratch global git configuration carries: the identity the `repo` fixture uses
#: (so a test that commits without configuring one still can), and nothing else.
SUITE_EMAIL = "t@example.com"
GLOBAL_CONFIG = f"[user]\n\tname = Test\n\temail = {SUITE_EMAIL}\n"

REAL_REPO = Path(__file__).resolve().parents[1]
HOME_ENV = "DDFLOW_SUITE_HOME"
BASELINE_ENV = "DDFLOW_SUITE_REAL_REPO_BASELINE"

#: Config keys another process legitimately writes to a shared repository while the suite runs.
_VOLATILE = ("branch.", "remote.", "submodule.", "worktree.")

#: Where roborev (an external companion some gates shell out to) keeps its daemon's runtime
#: file, relative to that daemon's ``HOME``: ``daemon.<pid>.json``, next to its SQLite
#: ``reviews.db``. A daemon the suite started inherits the scratch ``HOME`` below; when the
#: runner then deletes that ``HOME``, the daemon survives it and keeps holding its address over
#: a deleted database, failing every roborev gate afterwards (B7d61f8c094).
ROBOREV_RUNTIME = Path(".roborev") / "runtime"


def _short_parent() -> Path:
    """Where the scratch HOME is made: the lane's own temp folder, the one place in the project
    unreviewed code may write (bug B273df54c32). It was the folder above, which all lanes share, for
    a real roborev daemon's Unix socket (at most 107 bytes); a stub answers for roborev now."""
    return Path(tempfile.gettempdir())


def setting_vars() -> set[str]:
    """The variables that set a ddflow setting (``DDFLOW_<SECTION>_<KEY>``), but for
    ``KEPT_SECTIONS``. Read from the packaged defaults: ddflow is not imported this early."""
    folder = REAL_REPO / "ddflow/templates/default.d"
    files = [p for p in folder.glob("*.toml") if not p.name.startswith("gate-")]
    defaults = {k: v for p in files for k, v in tomllib.loads(p.read_text("utf-8")).items()}
    return {
        f"DDFLOW_{section}_{key}".upper()
        for section, keys in defaults.items()
        if isinstance(keys, dict) and section not in KEPT_SECTIONS
        for key in keys
    }


def isolate_environment(env: dict[str, str] | os._Environ[str] = os.environ) -> Path:
    """Strip ``REPO_VARS``, ``IDENTITY_VARS`` and ``setting_vars`` and point git's global/system
    configuration and ``HOME`` at a scratch directory (one per suite run: xdist workers inherit it).
    Returns that directory."""
    for var in (*REPO_VARS, *IDENTITY_VARS, *setting_vars()):
        env.pop(var, None)
    named = env.get(HOME_ENV, "")
    home = Path(named)
    if not named or not home.is_dir():
        home = Path(tempfile.mkdtemp(prefix="sh-", dir=_short_parent()))
        env[HOME_ENV] = str(home)
        atexit.register(_teardown, home)
    (home / "gitconfig").write_text(GLOBAL_CONFIG)
    env["HOME"] = str(home)
    env["XDG_CONFIG_HOME"] = str(home / "xdg")
    env["GIT_CONFIG_GLOBAL"] = str(home / "gitconfig")
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    # no test starts a real roborev daemon: the stub answers, nothing real starts (B3476f0e0df)
    import _roborev_stub as stub

    stub.first_on_path(env, stub.install(home))
    return home


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False  # no such process, or a pid too large to name a real one
    except PermissionError:
        return True
    return True


def _daemon_pid(pidfile: Path) -> int | None:
    """The positive pid a roborev daemon recorded in ``daemon.<pid>.json``: its ``pid`` field,
    with the file's ``daemon.<pid>`` name as the fallback — a torn file still being written must
    not hide a live daemon. ``None`` for anything not one positive process id: ``kill(0, sig)``
    and ``kill(-n, sig)`` signal a whole process GROUP, so a corrupt pid must never reach
    ``os.kill``."""
    try:
        pid = int(json.loads(pidfile.read_text())["pid"])
    except (OSError, OverflowError, ValueError, KeyError, TypeError):
        raw = pidfile.name.removeprefix("daemon.").removesuffix(".json")
        try:
            pid = int(raw)
        except OverflowError:
            return None
        except ValueError:
            return None
    return pid if 0 < pid <= _pid_max() else None


def _pid_max() -> int:
    """The host's largest possible pid; a larger value in a corrupt pidfile names no process
    and must not reach ``os.kill`` (over ``/proc`` it raises ``OverflowError``)."""
    try:
        return int(Path("/proc/sys/kernel/pid_max").read_text().strip())
    except (OSError, ValueError):
        return 1 << 22  # Linux PID_MAX_LIMIT where /proc is unavailable


def _is_roborev_daemon(pid: int) -> bool:
    """Whether ``pid`` is still the roborev *daemon* that wrote a pidfile under the scratch
    ``HOME``. A pidfile's pid may have been recycled by an unrelated process its daemon died
    earlier; its command line must still carry a ``daemon`` argument (what `roborev daemon
    run` launches), or the pid is left alone -- a roborev *client* (`roborev review <sha>`)
    and any other process are not the daemon."""
    try:
        tokens = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").split()
    except OSError:
        return False  # cannot prove it is the daemon: a pid it may name is left alone
    return tokens[:1] != [] and b"roborev" in tokens[0] and b"daemon" in tokens[1:]


def terminate_suite_daemons(home: Path, grace_s: float = 2.0) -> int:
    """Signal every roborev daemon whose runtime pidfile sits under ``home`` (a daemon the
    suite started inherits the scratch ``HOME`` and writes ``daemon.<pid>.json`` there), wait
    up to ``grace_s`` for each to exit, and SIGKILL any survivor. Only a daemon whose pid the
    pidfile names positive and whose command line still says roborev is touched, so the
    operator's real daemon under the real ``HOME`` and any pid an exited daemon's leftover
    file recycled are left alone. Returns how many such daemons it signaled (0 for a leftover
    pidfile naming a pid that was already gone)."""
    runtime = home / ROBOREV_RUNTIME
    if not runtime.is_dir():
        return 0
    pids = [
        pid
        for pidfile in sorted(runtime.glob("daemon.*.json"))
        if (pid := _daemon_pid(pidfile)) is not None and _is_roborev_daemon(pid)
    ]

    def ours_alive() -> list[int]:
        return [pid for pid in pids if _alive(pid) and _is_roborev_daemon(pid)]

    signaled = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OverflowError):
            continue
        signaled += 1
    deadline = time.monotonic() + grace_s
    alive = ours_alive()
    while alive and time.monotonic() < deadline:
        time.sleep(0.05)
        alive = ours_alive()
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OverflowError):
            pass
    return signaled


def roborev_processes() -> list[int]:
    """Pids of the live processes whose command is roborev (argv[0] says so): what a test run
    must not add to."""
    out = []
    for p in Path("/proc").glob("[0-9]*"):
        try:
            argv0 = (p / "cmdline").read_bytes().split(b"\0")[0]
        except OSError:
            continue
        if b"roborev" in argv0:
            out.append(int(p.name))
    return sorted(out)


def _cwd_under(pid: int, root: Path) -> bool:
    try:
        return (Path("/proc") / str(pid) / "cwd").resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def leaked_roborev(home: Path, *, under: Path | None = None) -> list[int]:
    """Pids of the live roborev daemons of this suite: ones that carry ``home`` as their ``HOME`` (a
    daemon inherits the scratch HOME) or, with ``under`` (the run's pytest base temp), stand inside it
    (a test that set its own HOME still ran its daemon in a tmp project). Not the whole system temp:
    the daemons of other runs live there too. Nothing may leave one behind."""
    want = f"HOME={home}".encode()
    found = []
    for pid in roborev_processes():
        try:
            env = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        if (want in env or (under is not None and _cwd_under(pid, under))) and _is_roborev_daemon(
            pid
        ):
            found.append(pid)
    return found


def leak_verdict(home: Path, exitstatus: int, under: Path | None = None) -> tuple[int, str]:
    """``(exit status, message)`` of a finished run: a roborev process of this suite still alive
    makes the run fail (status 1) and names the pids; otherwise the status is unchanged."""
    pids = leaked_roborev(home, under=under)
    if pids:
        return 1, "a roborev process of the suite is still alive: pids " + ", ".join(map(str, pids))
    return int(exitstatus), ""


def _teardown(home: Path) -> None:
    """Remove the scratch ``HOME`` the suite was isolated into — killing any roborev daemon
    the suite spawned there first, so none is orphaned holding its address over a deleted
    database (B7d61f8c094)."""
    terminate_suite_daemons(home)
    shutil.rmtree(home, ignore_errors=True)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(REAL_REPO), *args], capture_output=True, text=True, timeout=60
    )


_CONFIG_UNREADABLE = "could not read"


def _config_snapshot() -> dict[str, object]:
    common = _git("rev-parse", "--git-common-dir").stdout.strip()
    cfg = (REAL_REPO / common / "config") if common else None
    if cfg is None or not cfg.is_file():
        return {"config": None, "bare": None}
    listed = None
    for _ in range(2):  # a busy shared .git can make one read fail or come back wholly empty
        try:
            result = subprocess.run(
                ["git", "config", "--file", str(cfg), "--list"],
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            listed = result.stdout.splitlines()
            if listed:
                break
    if not listed:  # a real repository config has entries; twice-empty is not evidence of removal
        return {"config": _CONFIG_UNREADABLE, "bare": _CONFIG_UNREADABLE}
    kept = sorted(line for line in listed if not line.startswith(_VOLATILE))
    bare = [line for line in listed if line.startswith("core.bare=")]
    return {"config": kept, "bare": bare}


#: The subjects of the commits the suite's own fixtures make ("init" by the author the
#: fixtures configure): finding one on the real repository's branch is the leak itself.
STRAY_SUBJECTS = ("init", "Test init")


def _head() -> str:
    return _git("rev-parse", "-q", "--verify", "HEAD").stdout.strip()


def stray_commits(since: str) -> list[str]:
    """Fixture-made commits on the real repository's HEAD since ``since`` (a commit id), and a
    line saying so when ``since`` is no longer an ancestor of HEAD (the branch was rewritten)."""
    head = _head()
    if not since or not head or head == since:
        return []
    if _git("merge-base", "--is-ancestor", since, head).returncode != 0:
        return [f"HEAD {since[:8]} is no longer an ancestor of {head[:8]} (branch rewritten)"]
    rows = _git("log", "--format=%h %ae %s", f"{since}..{head}").stdout.splitlines()
    out = []
    for row in rows:
        sha, email, subject = [*row.split(" ", 2), "", ""][:3]
        if email == SUITE_EMAIL or subject in STRAY_SUBJECTS:
            out.append(f"{sha} {subject}")
    return out


#: The gate whose command runs in the agent's OWN worktree, where the agent may keep editing
#: while it runs (`ddflow gate run unit_tests`); `ci` and the hooks run in a scratch checkout.
LIVE_TREE_GATE = "unit_tests"


def tracked_status(lines: list[str]) -> list[str]:
    """The `status --porcelain` lines the guard compares. Under the `unit_tests` gate (the
    suite runs in the agent's live worktree) only the INDEX side of each line: what a fixture's
    stray `git add` leaves (`A `, `M `, an intent-to-add ` A`). An unstaged edit (`" M"`, or the
    worktree column turning `M ` into `MM`) is the agent working on a test while the gate runs
    it (B-test-suite-guard-fires-on-concurrent-edit). KNOWN LIMIT, accepted: there the suite
    writing a tracked file WITHOUT `git add` cannot be told from the agent's edit and is not
    caught; everywhere else (a scratch checkout, a hook, a hand run) every line is compared."""
    if os.environ.get("DDFLOW_RUNNING_GATE") != LIVE_TREE_GATE:
        return sorted(lines)
    index_side = []
    for line in lines:
        x, path = line[:1], line[3:]
        if line[:2] == " A":
            index_side.append(f" A {path}")  # intent-to-add: the index holds an entry
        elif x not in (" ", "?", ""):
            index_side.append(f"{x}  {path}")
    return sorted(index_side)


def snapshot(*, status: bool = True) -> dict[str, object]:
    """The real repository's local config, ``core.bare``, HEAD and tracked-file status (less
    ``.ddflow``, which ddflow itself keeps writing)."""
    snap = _config_snapshot()
    snap["head"] = _head()
    if status:
        r = _git("status", "--porcelain", "--untracked-files=no", "--", ".", ":(exclude).ddflow")
        snap["status"] = tracked_status(r.stdout.splitlines()) if r.returncode == 0 else None
    return snap


def _config_unreadable(before: dict[str, object], after: dict[str, object]) -> bool:
    if any(
        snap.get(key) == _CONFIG_UNREADABLE
        for snap in (before, after)
        for key in ("config", "bare")
    ):
        return True
    return (
        bool(before.get("config") or before.get("bare"))
        and after.get("config") == []
        and after.get("bare") == []
    )


def _changes(before: dict[str, object], after: dict[str, object]) -> list[str]:
    out = []
    if before.get("head") and (stray := stray_commits(str(before["head"]))):
        out.append(f"fixture commits on the real branch: {stray}")
    config_unreadable = _config_unreadable(before, after)
    for key in sorted(after):
        if key in ("config", "bare") and config_unreadable:
            out.append(f"{key}: {_CONFIG_UNREADABLE}")
        elif key != "head" and key in before and before[key] != after[key]:
            old, new = before[key] or [], after[key] or []
            gone = [x for x in old if x not in new]  # type: ignore[union-attr]
            came = [x for x in new if x not in old]  # type: ignore[union-attr]
            out.append(f"{key}: removed {gone}, added {came}")
    return out


def _baseline() -> dict[str, object]:
    raw = os.environ.get(BASELINE_ENV)
    if raw:
        return json.loads(raw)
    snap = snapshot()
    os.environ[BASELINE_ENV] = json.dumps(snap)
    return snap


isolate_environment()
_BASELINE = _baseline()


@pytest.fixture(scope="module", autouse=True)
def _real_repo_config_untouched(request: pytest.FixtureRequest):
    """After each test module: the real repository's config and ``core.bare`` are as they were."""
    yield
    changed = _changes(_BASELINE, snapshot(status=False))
    if changed:
        detail = "; ".join(changed)
        if any(change.endswith(f": {_CONFIG_UNREADABLE}") for change in changed):
            pytest.fail(
                f"{request.module.__name__}: could not verify the REAL repository {REAL_REPO}: "
                f"{detail}. An unreadable after-read is inconclusive, not a repository change "
                "blamed on this module.",
                pytrace=False,
            )
        pytest.fail(
            f"{request.module.__name__} (or a test run beside it) changed the REAL repository "
            f"{REAL_REPO}: {detail}. A git command ran without an explicit "
            "cwd/-C, or git was redirected by GIT_DIR (tests/_isolation.py).",
            pytrace=False,
        )


def _updating(session: pytest.Session) -> bool:
    """Whether this session re-records pin files (a snapshot update, `DDFLOW_UPDATE_GOLDEN`):
    changing tracked files is its job (`ddflow pins regenerate` runs it)."""
    config = getattr(session, "config", None)
    return bool(os.environ.get("DDFLOW_UPDATE_GOLDEN")) or bool(
        config is not None and config.getoption("update_snapshots", False)
    )


def _hand_recorded(config: pytest.Config, files: set[str]) -> list[str]:
    """The pin recipes this session would re-record: their test files are collected and what
    makes them write (the recipe's `env`, or `--snapshot-update`) is on."""
    recipes = REAL_REPO / ".ddflow" / "pins.toml"
    if os.environ.get("DDFLOW_PINS_REGENERATE") or not recipes.is_file():
        return []
    out = []
    for pin in tomllib.loads(recipes.read_text("utf-8")).get("pin", []):
        named = [a.partition("::")[0].rstrip("/") for a in pin["regen"]]
        paths = [a for a in named if a == "tests" or a.startswith("tests/")]
        env = pin.get("env", {})
        writes = any(os.environ.get(k) for k in env)  # each test honours its own one
        if "--snapshot-update" in pin["regen"]:
            writes = writes or bool(config.getoption("update_snapshots", False))
        if writes and any(f == p or f.startswith(f"{p}/") for f in files for p in paths):
            out.append(pin["name"])
    return out


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Bb63b008bba: a pin file is re-recorded by `ddflow pins regenerate`, which asks for the
    approval; a session started by hand to rewrite one stops before it writes. (`ddflow merge`
    refuses such content whatever wrote it: `[merge].unapproved_pins`.)"""
    root = REAL_REPO.resolve()
    files = {str(i.path.relative_to(root)) for i in items if i.path.is_relative_to(root)}
    if names := _hand_recorded(config, files):
        runs = "; ".join(f"ddflow pins regenerate --only {n} --approval request" for n in names)
        raise pytest.UsageError(
            "this run would re-record pin files with no approval, and `ddflow merge` refuses "
            f"what it writes. Re-record them with: {runs} (a person: without --approval)"
        )


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    changed = _changes(_BASELINE, snapshot(status=not _updating(session)))
    if changed:
        detail = "; ".join(changed)
        if any(change.endswith(f": {_CONFIG_UNREADABLE}") for change in changed):
            print(f"\nREAL repository guard could not verify {REAL_REPO}: {detail}")
        else:
            print(f"\nREAL repository {REAL_REPO} was modified by the suite: {detail}")
        session.exitstatus = 1
