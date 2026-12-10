"""The project-local temp root (TMP-root, D-project-local-tmp-2026-11-23).

ddflow-made temp data lives under ``<project>/.ddflow/local/tmp/<lane>/`` (mode 0700): the one
helper (`services.tmproot`) resolves it, `fsio` routes every scratch door through it for the
length of a command, and every child gets ``TMPDIR`` (and pytest's ``PYTEST_DEBUG_TEMPROOT``)
from it. The system temp is used only when the operator opts in.
"""

from __future__ import annotations

import ast
import errno
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.adapters import fsio
from ddflow.config import Config
from ddflow.services import tmproot as TR
from ddflow.services import tmpspill as TS

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = True  # scans the whole package source: no import closure reaches it (Bf3cadcc85c)


def _cfg(**knobs) -> Config:
    cfg = Config()
    for k, v in knobs.items():
        setattr(cfg.tmp, k, v)
    return cfg


def _configured_lane(repo: Path, cfg: Config, lane: str) -> Path:
    """The documented lane path, derived independently of ``tmproot.lane_dir``."""
    configured = cfg.tmp.root.strip()
    if configured:
        root = Path(configured).expanduser()
        root = root if root.is_absolute() else repo / root
    elif cfg.tmp.allow_system:
        root = fsio.system_temp_root()
    else:
        root = repo / ".ddflow" / "local" / "tmp"
    return root / lane


# -- the knobs ----------------------------------------------------------------------------


def test_the_knobs_are_declared_with_the_safe_defaults():
    t = Config().tmp
    assert t.root == "" and t.allow_system is False
    assert t.max_bytes == 5 * 1024**3 and t.cache_in_project is True
    assert t.tests_in_project is True  # flipped by TMP-pytest-retention (was off in TMP-root)


# -- resolving the root -------------------------------------------------------------------


def test_the_default_root_is_the_projects_git_ignored_local_tmp_never_the_system_temp(tmp_path):
    repo = tmp_path / "proj"
    assert TR.shared_root(repo, _cfg()) == repo / ".ddflow" / "local" / "tmp"
    assert TR.lane_dir(repo, _cfg(), "lane-1") == repo / ".ddflow" / "local" / "tmp" / "lane-1"


def test_the_system_temp_needs_an_opt_in_and_an_explicit_root_is_one(tmp_path):
    repo = tmp_path / "proj"
    assert TR.shared_root(repo, _cfg(allow_system=True)) == Path(tempfile.gettempdir())
    elsewhere = tmp_path / "elsewhere"
    assert TR.shared_root(repo, _cfg(root=str(elsewhere))) == elsewhere
    assert TR.shared_root(repo, _cfg(root="scratch/t")) == repo / "scratch" / "t"


def test_a_lane_name_can_never_leave_the_root(tmp_path):
    repo = tmp_path / "proj"
    root = TR.shared_root(repo, _cfg())
    for name in ("../../etc", "/abs/path", "a/b", "", "  ", "x" * 300):
        d = TR.lane_dir(repo, _cfg(), name)
        assert d.parent == root and ".." not in d.name and "/" not in d.name and d.name
        assert len(d.name) <= TR.LANE_NAME_MAX


def test_creating_the_lane_dir_makes_it_private_and_git_ignored(tmp_path):
    repo = tmp_path / "proj"
    d = TR.lane_dir(repo, _cfg(), "me", create=True)
    assert d.is_dir() and stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE(d.parent.stat().st_mode) == 0o700
    assert (d.parent / ".gitignore").read_text().strip().endswith("*")


# -- the scope: tempfile and every child follow it ----------------------------------------


def test_inside_the_scope_every_scratch_door_is_the_project_and_afterwards_it_is_restored(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("TMPDIR", raising=False)
    repo = tmp_path / "proj"
    monkeypatch.setenv("PYTEST_DEBUG_TEMPROOT", "/ambient/parent-lane")
    before = (
        tempfile.tempdir, os.environ.get("TMPDIR"), os.environ.get("PYTEST_DEBUG_TEMPROOT"),
        fsio.temp_root(),
    )  # fmt: skip
    with TR.active(repo, _cfg(), "me"):
        lane = TR.lane_dir(repo, _cfg(), "me")
        assert fsio.temp_root() == TR.shared_root(repo, _cfg())
        with fsio.scratch_dir("x-") as d:
            assert d.parent == lane
        free = fsio.unused_dir("y-")
        assert free.parent == lane and not free.exists()
        with fsio.TemporaryDirectory(prefix="z-") as t:
            assert Path(t).parent == lane
        with fsio.temp_text("hi") as p:
            assert p.parent == lane
        assert os.environ["TMPDIR"] == str(lane)
        assert os.environ["PYTEST_DEBUG_TEMPROOT"] == str(lane)
        assert fsio.system_temp_root() == Path(before[3])
    after = (
        tempfile.tempdir, os.environ.get("TMPDIR"), os.environ.get("PYTEST_DEBUG_TEMPROOT"),
        fsio.temp_root(),
    )  # fmt: skip
    assert after == before


def test_a_scope_makes_the_lane_folder_at_once_for_the_children_it_exports_to(tmp_path):
    """`PYTEST_DEBUG_TEMPROOT` is a folder pytest makes `pytest-of-<user>` in without parents: the
    folder exists from the moment the scope exports it (Bcd287aca05), not at first use."""
    repo = tmp_path / "proj"
    with TR.active(repo, _cfg(), "me"):
        assert (repo / ".ddflow" / "local" / "tmp" / "me").is_dir()


def test_scopes_that_end_out_of_order_never_fall_back_to_the_system_temp(tmp_path):
    """Two threads can overlap their scopes: the first to end must not hand the other the system
    temp, and the last to end restores the process."""
    a, b = tmp_path / "a", tmp_path / "b"
    before = (tempfile.tempdir, os.environ.get("TMPDIR"))
    first = TR.active(a, _cfg(), "one")
    second = TR.active(b, _cfg(), "two")
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)  # ends first although entered first
    assert fsio.temp_root().is_relative_to(b) and Path(tempfile.gettempdir()).is_relative_to(b)
    assert os.environ["TMPDIR"].startswith(str(b))
    second.__exit__(None, None, None)
    assert (tempfile.tempdir, os.environ.get("TMPDIR")) == before


def test_scopes_nest_and_restore_in_order(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    with TR.active(a, _cfg(), "one"):
        with TR.active(b, _cfg(), "two"):
            assert fsio.temp_root().is_relative_to(b)
        assert fsio.temp_root().is_relative_to(a)


def test_the_system_opt_in_leaves_the_process_temp_untouched(tmp_path):
    before = tempfile.gettempdir()
    with TR.active(tmp_path / "proj", _cfg(allow_system=True), "me"):
        assert tempfile.gettempdir() == before and fsio.temp_root() == Path(before)


# -- children -----------------------------------------------------------------------------


def test_a_lane_gets_its_own_tmpdir_not_the_launchers(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    monkeypatch.setenv("TMPDIR", "/launcher/tmp")
    env = TR.env_for(repo, _cfg(cache_in_project=False), "lane-7", create=True)
    lane = repo / ".ddflow" / "local" / "tmp" / "lane-7"
    assert env["TMPDIR"] == str(lane) and env["PYTEST_DEBUG_TEMPROOT"] == str(lane)
    assert env["TMP"] == str(lane) and env["TEMP"] == str(lane)
    assert lane.is_dir()
    assert "UV_CACHE_DIR" not in env and "XDG_CACHE_HOME" not in env


def test_child_tool_output_temp_contract_uses_the_lane_root(tmp_path):
    repo = tmp_path / "proj"
    env = TR.env_for(repo, _cfg(cache_in_project=False), "lane-tool", create=True)
    lane = repo / ".ddflow" / "local" / "tmp" / "lane-tool"
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, tempfile; "
            "assert os.environ['TMPDIR'] == os.environ['TMP'] == os.environ['TEMP']; "
            "print(tempfile.mkdtemp(prefix='copilot-tool-output-'))",
        ],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    spill = Path(child.stdout.strip())
    assert spill.is_dir()
    assert spill.parent == lane


def test_env_for_makes_its_exported_root_before_a_child_uses_it(tmp_path):
    """B7c2eee108b: pytest creates ``pytest-of-<user>`` without making its exported parent."""
    repo = tmp_path / "proj"
    env = TR.env_for(repo, _cfg(cache_in_project=False), "lane-7")
    lane = repo / ".ddflow" / "local" / "tmp" / "lane-7"
    assert env["TMPDIR"] == str(lane)
    assert env["PYTEST_DEBUG_TEMPROOT"] == str(lane)

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from pathlib import Path; "
            "root = Path(os.environ['PYTEST_DEBUG_TEMPROOT']); "
            "(root / 'pytest-of-unknown').mkdir()",
        ],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert lane.is_dir() and stat.S_IMODE(lane.stat().st_mode) == 0o700


def test_the_caches_move_into_the_project_unless_turned_off(tmp_path):
    repo = tmp_path / "proj"
    assert "UV_CACHE_DIR" not in TR.env_for(repo, _cfg(cache_in_project=False), "lane-7")
    env = TR.env_for(repo, _cfg(), "lane-7")
    shared = repo / ".ddflow" / "local" / "tmp"
    assert env["UV_CACHE_DIR"] == str(shared / "cache" / "uv")
    assert env["XDG_CACHE_HOME"] == str(shared / "cache" / "xdg")


def test_a_gate_or_ci_test_command_is_in_the_project_unless_the_knob_says_otherwise(
    tmp_path, monkeypatch
):
    """The test command makes its temporary files in the lane folder (`[tmp].tests_in_project`, on
    by default); turned off it keeps the caller's."""
    from ddflow.services import gateenv

    repo = tmp_path / "proj"
    monkeypatch.setenv("TMPDIR", "/callers/tmp")
    monkeypatch.setenv("TMP", "/callers/tmp")
    monkeypatch.setenv("TEMP", "/callers/tmp")
    monkeypatch.delenv("PYTEST_DEBUG_TEMPROOT", raising=False)
    lane = repo / ".ddflow" / "local" / "tmp" / "me"
    with TR.active(repo, _cfg(), "me"):
        assert os.environ["TMPDIR"] == str(lane)  # ddflow itself and its other children
        assert os.environ["TMP"] == str(lane)
        assert os.environ["TEMP"] == str(lane)
        off = Config()
        off.tmp.tests_in_project = False
        env = gateenv.child_env(off, ci=True)
        assert env["TMPDIR"] == "/callers/tmp" and "PYTEST_DEBUG_TEMPROOT" not in env
        assert env["TMP"] == "/callers/tmp" and env["TEMP"] == "/callers/tmp"
        env = gateenv.child_env(Config(), ci=True)  # the default: the project's folder
        assert env["TMPDIR"] == str(lane) and env["PYTEST_DEBUG_TEMPROOT"] == str(lane)
        assert lane.is_dir()  # made for the child that inherits it


def test_an_unset_callers_temp_is_unset_again_for_the_test_command(tmp_path, monkeypatch):
    from ddflow.services import gateenv

    monkeypatch.delenv("TMPDIR", raising=False)
    monkeypatch.delenv("TMP", raising=False)
    monkeypatch.delenv("TEMP", raising=False)
    with TR.active(tmp_path / "proj", _cfg(), "me"):
        assert "TMPDIR" in os.environ
        off = Config()
        off.tmp.tests_in_project = False
        assert "TMPDIR" not in gateenv.child_env(off, ci=True)
        assert "TMP" not in gateenv.child_env(off, ci=True)
        assert "TEMP" not in gateenv.child_env(off, ci=True)


def test_a_child_python_makes_its_temp_files_in_the_lane_dir(tmp_path):
    repo = tmp_path / "proj"
    env = {**os.environ, **TR.env_for(repo, _cfg(), "lane-9", create=True)}
    got = subprocess.run(
        [sys.executable, "-c", "import tempfile;print(tempfile.mkdtemp())"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    assert Path(got).parent == repo / ".ddflow" / "local" / "tmp" / "lane-9"


# -- the AF_UNIX path limit ---------------------------------------------------------------


def test_the_socket_dir_is_short_per_lane_and_stable(monkeypatch):
    short = Path(
        tempfile.mkdtemp(prefix="t", dir="/tmp")
    )  # a short project path, whatever the runner
    try:
        repo = short / "p"
        a = TR.socket_dir(repo, _cfg(), "lane-1", create=True)
        assert a.parent == TR.shared_root(repo, _cfg()) / "s" and a.is_dir()
        assert a == TR.socket_dir(repo, _cfg(), "lane-1")
        assert a != TR.socket_dir(repo, _cfg(), "lane-2")
        assert len(str(a / "x.sock").encode()) <= TR.SOCKET_PATH_MAX
    finally:
        shutil.rmtree(short, ignore_errors=True)


def _deep(base: Path, at_least: int = 120) -> Path:
    """``base`` with directories nested until its path is at least ``at_least`` bytes, whatever the base."""
    path = base
    while len(str(path).encode()) < at_least:
        path = path / ("d" * 40)
    return path


@pytest.mark.parametrize("base_len", [10, 300])
def test_a_deep_project_fails_closed_naming_the_length_not_a_broken_socket(tmp_path, base_len):
    base = (
        tmp_path if base_len < 100 else tmp_path / ("b" * max(1, base_len - len(str(tmp_path)) - 1))
    )
    deep = _deep(base)
    assert len(str(deep).encode()) >= 120
    with pytest.raises(TR.TmpError) as e:
        TR.socket_dir(deep, _cfg(), "lane-1")
    assert str(TR.SOCKET_PATH_MAX) in str(e.value) and "[tmp].root" in str(e.value)
    # and a short explicit root is the way out
    ok = TR.socket_dir(deep, _cfg(root="/tmp/ddt"), "lane-1")
    assert len(str(ok / "x.sock").encode()) <= TR.SOCKET_PATH_MAX


# -- the wiring ---------------------------------------------------------------------------


def test_a_cli_command_runs_inside_the_scope_and_leaves_it_after(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "work", "tmp", "--agent", "lane-x")
    assert code == 0, (out, err)
    expected = _configured_lane(repo, Config.load(repo), "lane-x")
    assert str(expected) in out
    assert tempfile.tempdir is None or "lane-x" not in str(tempfile.tempdir)


def test_the_ci_scratch_tree_is_made_in_the_lane_dir(repo):
    from ddflow.services.ci import scratch as S

    run_cli(repo, "init")
    cfg = Config.load(repo)
    with TR.active(repo, cfg, "me"):
        with S.merge_tree(repo, "HEAD", "") as (tree, fail):
            assert tree is not None, fail
            assert Path(tree).parent == _configured_lane(repo, cfg, "me")
            # ddflow still knows its own scratch tree: the foreign-launch guard excuses it and
            # `cleanup` treats a markerless one there as ci's (not "a name made elsewhere")
            from ddflow.services import install_info as II
            from ddflow.services.cleanup import plan as CP

            assert II._is_scratch_tree(Path(tree))
            assert CP._under_sys_tmp(Path(tree))


def test_a_scratch_tree_under_an_explicit_root_is_still_known_as_ddflows_own(repo, tmp_path):
    """The folder shape `.ddflow/local/tmp` cannot name an explicit `[tmp].root`; the scope can."""
    from ddflow.services import install_info as II
    from ddflow.services.ci import scratch as S

    run_cli(repo, "init")
    cfg = _cfg(root=str(tmp_path / "elsewhere"))
    with TR.active(repo, cfg, "me"):
        with S.merge_tree(repo, "HEAD", "") as (tree, fail):
            assert tree is not None, fail
            assert Path(tree).parent == tmp_path / "elsewhere" / "me"
            assert II._is_scratch_tree(Path(tree))


def test_the_lane_launch_env_carries_the_lanes_own_tmpdir(repo):
    from ddflow.services.lanes import prepare as P

    cfg = Config.load(repo)
    env = P.lane_tmp_env(repo, cfg, "lane-3")
    assert env["TMPDIR"] == str(_configured_lane(repo, cfg, "lane-3"))


# -- one home for tempfile ----------------------------------------------------------------


def test_no_ddflow_module_outside_the_fsio_adapter_calls_tempfile():
    """The ratchet: `tempfile` is imported and used in `ddflow/adapters/fsio.py` and nowhere else,
    so a new scratch site cannot bypass the project temp root."""
    offenders = []
    for path in (ROOT / "ddflow").rglob("*.py"):
        if path == ROOT / "ddflow" / "adapters" / "fsio.py":
            continue
        tree = ast.parse(path.read_text("utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(a.name == "tempfile" for a in node.names):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
            if isinstance(node, ast.ImportFrom) and node.module == "tempfile":
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
            if isinstance(node, ast.Call) and any(  # importlib.import_module("tempfile")
                isinstance(a, ast.Constant) and a.value == "tempfile" for a in node.args
            ):
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not offenders, offenders


def test_a_work_note_still_calls_the_system_temp_the_place_a_restart_wipes(tmp_path, monkeypatch):
    """`WORK_ONLY_IN_TMP` is about the directory a restart wipes: the system temp, not the project's."""
    from ddflow.services import workdir as WD

    repo = tmp_path / "proj"
    monkeypatch.setattr(fsio, "system_temp_root", lambda: tmp_path / "systemtmp")
    with TR.active(repo, _cfg(), "me"):
        inside = str(TR.lane_dir(repo, _cfg(), "me") / "brief.md")
        assert WD.tmp_notes(Config(), [("a", inside)], repo) == []
        sys_brief = str(fsio.system_temp_root() / "brief.md")
        assert len(WD.tmp_notes(Config(), [("a", sys_brief)], repo)) == 1


# -- the shared package cache is measured best effort (Bed25e1690b, Bd8eb4b78f9) ----------------


def _cache(tmp_path, **knobs):
    repo = tmp_path / "proj"
    cfg = _cfg(**knobs)
    cache = TR.shared_root(repo, cfg) / "cache"
    (cache / "uv").mkdir(parents=True)
    (cache / "uv" / "wheel").write_bytes(b"x" * 100)
    return repo, cfg, cache


def test_a_cache_that_changes_while_listed_is_measured_best_effort_not_refused(
    tmp_path, monkeypatch
):
    repo, cfg, cache = _cache(tmp_path, cache_max_bytes=10_000)
    real_iterdir = Path.iterdir

    def writer_after_first_entry(path):
        def entries():
            armed = path == cache / "uv"
            for entry in real_iterdir(path):
                yield entry
                if armed:
                    armed = False  # one writer step: a created entry changes the directory version
                    (cache / "uv" / "created-while-listed").mkdir()

        return entries()

    monkeypatch.setattr(Path, "iterdir", writer_after_first_entry)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings=warnings) == 0  # no TmpError, under the cap
    assert warnings and "cache" in warnings[0] and "changed" in warnings[0]
    assert (cache / "uv" / "wheel").is_file()  # under the cap: nothing was emptied


def test_a_cache_file_that_vanishes_during_the_walk_is_skipped_with_a_warning(
    tmp_path, monkeypatch
):
    repo, cfg, cache = _cache(tmp_path, cache_max_bytes=10_000)
    (cache / "uv" / "gone").write_bytes(b"y")
    real_stat = Path.stat

    def stat_then_vanish(path, *args, **kwargs):
        if path.name == "gone":
            raise FileNotFoundError(2, "raced away")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_then_vanish)
    got = TR.usage(cache, tolerant=True)
    assert not got.error and got.skipped >= 1 and got.bytes == 100
    strict = TR.usage(cache)
    assert strict.error  # the lane tree keeps its strict reading
    warnings: list[str] = []
    TR.trim_cache(repo, cfg, warnings=warnings)
    assert warnings and "vanished" in warnings[0]


def test_a_cache_past_its_cap_is_still_emptied_despite_a_race_warning(tmp_path, monkeypatch):
    repo, cfg, cache = _cache(tmp_path, cache_max_bytes=10)
    (cache / "uv" / "gone").write_bytes(b"y")
    real_stat = Path.stat

    def stat_then_vanish(path, *args, **kwargs):
        if path.name == "gone":
            raise FileNotFoundError(2, "raced away")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat_then_vanish)
    warnings: list[str] = []
    assert TR.trim_cache(repo, cfg, warnings=warnings) == 100
    monkeypatch.undo()
    assert not list(cache.iterdir())


def test_a_cache_that_cannot_be_read_at_all_is_still_refused_visibly(tmp_path, monkeypatch):
    repo, cfg, cache = _cache(tmp_path)
    real_iterdir = Path.iterdir

    def denied(path):
        if path == cache / "uv":
            raise PermissionError(13, "denied")
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    with pytest.raises(TR.TmpError, match="could not be measured"):
        TR.trim_cache(repo, cfg)


def test_a_concurrent_writer_and_deleter_never_fail_the_cache_measurement(tmp_path):
    import threading

    repo, cfg, cache = _cache(tmp_path, cache_max_bytes=10**9)
    stop = threading.Event()

    def churn(n):
        i = 0
        while not stop.is_set():
            d = cache / "xdg" / f"w{n}-{i % 20}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "f").write_bytes(b"z" * 10)
            shutil.rmtree(d, ignore_errors=True)
            i += 1

    threads = [threading.Thread(target=churn, args=(n,)) for n in range(3)]
    for t in threads:
        t.start()
    try:
        for _ in range(200):
            TR.trim_cache(repo, cfg, warnings=[])
    finally:
        stop.set()
        for t in threads:
            t.join()


def test_admission_survives_a_baseline_writer_churning_the_lane_folder(tmp_path):
    import threading

    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**9)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    stop = threading.Event()

    def churn(n):
        i = 0
        while not stop.is_set():
            d = lane / f"pytest-of-u-{n}-{i % 20}"
            d.mkdir(exist_ok=True)
            (d / "f").write_bytes(b"z" * 10)
            shutil.rmtree(d, ignore_errors=True)
            i += 1

    writers = [threading.Thread(target=churn, args=(n,)) for n in range(3)]
    for t in writers:
        t.start()
    try:
        for _ in range(200):
            TR._check(lane, "me", 10**9, [])  # never a TmpError while below the cap
    finally:
        stop.set()
        for t in writers:
            t.join()


def test_a_cache_directory_that_vanishes_while_walked_and_one_refilled_while_emptied(
    tmp_path, monkeypatch
):
    repo, cfg, cache = _cache(tmp_path, cache_max_bytes=10)
    (cache / "xdg" / "sub").mkdir(parents=True)
    (cache / "xdg" / "sub" / "f").write_bytes(b"q" * 50)
    real_iterdir = Path.iterdir

    def vanish_on_list(path):
        if path == cache / "xdg" / "sub":
            raise FileNotFoundError(2, "removed by another lane")
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", vanish_on_list)
    got = TR.usage(cache, tolerant=True)
    assert not got.error and got.skipped >= 1
    monkeypatch.undo()

    seen: list[str] = []

    def refilled(child):
        seen.append(child.name)
        raise OSError(errno.ENOTEMPTY, "Directory not empty")

    monkeypatch.setattr(TR.IFS, "rmtree_owned", refilled)
    warnings: list[str] = []
    TR.trim_cache(repo, cfg, warnings=warnings)  # no exception; said as a warning
    assert sorted(seen) == ["uv", "xdg"]  # every child was tried: one refill never stops the rest
    assert sum("could not be fully emptied" in w for w in warnings) == 2

    tried: list[str] = []

    def read_only(child):
        tried.append(child.name)
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(TR.IFS, "rmtree_owned", read_only)
    with pytest.raises(TR.TmpError, match="could not be emptied"):  # not a race: visible
        TR.trim_cache(repo, cfg)
    assert sorted(tried) == ["uv", "xdg"]  # ...but only after every child was tried


def test_ensure_room_says_a_race_on_stderr_and_does_not_refuse(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**9)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    (lane / "sub").mkdir()
    real_iterdir = Path.iterdir

    def vanish(path):
        if path == lane / "sub":
            raise FileNotFoundError(2, "gone")
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", vanish)
    TR.ensure_room(repo, cfg, "me")
    assert "changed while it was measured" in capsys.readouterr().err


def test_a_tolerant_walk_that_stops_at_the_file_cap_is_still_truncated(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for i in range(5):
        (cache / f"f{i}").write_bytes(b"x")
    got = TR.usage(cache, max_files=2, tolerant=True)
    assert got.truncated and not got.error  # the cap is a refusal of its own, race or not


# --- harness tool-output spill contract (DX-lane-tool-output-tmp) -------------------------------


def test_spill_env_names_get_the_lane_root_for_a_harness_with_its_own_variable(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_env=["COPILOT_TOOL_OUTPUT_DIR", "TMPDIR"])
    env = TR.env_for(repo, cfg, "lane-a")
    lane = str(TR.lane_dir(repo, cfg, "lane-a"))
    assert env["COPILOT_TOOL_OUTPUT_DIR"] == lane and env["TMPDIR"] == lane


def test_system_opt_in_exports_no_spill_env(tmp_path):
    cfg = _cfg(allow_system=True, spill_env=["X_SPILL"])
    assert TR.env_for(tmp_path, cfg, "l") == {}


def test_a_harness_listed_unrelocatable_is_reported_not_claimed_isolated(tmp_path):
    cfg = _cfg(spill_unrelocatable=["stubborn"])
    assert TS.gap(cfg, "stubborn", TR.is_system(tmp_path, cfg)) != ""
    assert "stubborn" in TS.gap(cfg, "stubborn", TR.is_system(tmp_path, cfg))
    assert TS.gap(cfg, "other", TR.is_system(tmp_path, cfg)) == ""


def test_the_system_opt_in_is_reported_as_a_spill_gap_for_every_harness(tmp_path):
    cfg = _cfg(allow_system=True)
    assert "system" in TS.gap(cfg, "any", TR.is_system(tmp_path, cfg))


def test_spill_files_are_trimmed_oldest_first_to_the_cap_and_others_kept(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_max_bytes=250)
    lane = TR.lane_dir(repo, cfg, "l", create=True)
    for i, name in enumerate(
        ["copilot-tool-output-1", "copilot-tool-output-2", "copilot-tool-output-3"]
    ):
        p = lane / name
        p.write_bytes(b"x" * 100)
        os.utime(p, (1000 + i, 1000 + i))
    keep = lane / "unrelated.txt"
    keep.write_bytes(b"y" * 500)
    removed = TS.trim(TR.lane_dir(repo, cfg, "l"), cfg)
    assert removed == 100
    assert not (lane / "copilot-tool-output-1").exists()
    assert (lane / "copilot-tool-output-2").exists() and keep.exists()


def test_spill_directories_are_trimmed_too_and_a_symlink_is_never_followed(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_max_bytes=0)
    lane = TR.lane_dir(repo, cfg, "l", create=True)
    d = lane / "x-tool-output-dir"
    d.mkdir()
    (d / "f").write_bytes(b"z" * 10)
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep me")
    (lane / "y-tool-output-link").symlink_to(outside)
    TS.trim(TR.lane_dir(repo, cfg, "l"), cfg)
    assert not d.exists() and outside.read_bytes() == b"keep me"


def test_lane_env_trims_spill_at_launch_and_still_counts_spill_in_the_lane_total(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_max_bytes=10, max_bytes=10_000)
    lane = TR.lane_dir(repo, cfg, "l", create=True)
    (lane / "a-tool-output-1").write_bytes(b"x" * 100)
    TR.lane_env(repo, cfg, "l")
    assert not (lane / "a-tool-output-1").exists()
    (lane / "b-tool-output-2").write_bytes(b"x" * 5)
    assert TR.usage(lane).bytes >= 5  # room accounting covers spill files


def test_prepare_notes_an_unrelocatable_harness(tmp_path):
    from ddflow.services.lanes import prepare as P

    cfg = _cfg(spill_unrelocatable=["h1"])
    assert "h1" in P.spill_note(tmp_path, cfg, "h1")
    assert P.spill_note(tmp_path, cfg, "h2") == ""


def test_a_spill_env_name_with_a_hyphen_or_a_dot_is_exported_not_dropped(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_env=["X-SPILL.DIR", "bad=name", ""])
    env = TR.env_for(repo, cfg, "l")
    assert env["X-SPILL.DIR"] == str(TR.lane_dir(repo, cfg, "l"))
    assert "bad=name" not in env and "" not in env


@pytest.mark.parametrize("pattern", ["..", ".", "*/*", "../*"])
def test_a_spill_glob_can_only_ever_match_direct_children_of_the_lane_folder(tmp_path, pattern):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_globs=[pattern], spill_max_bytes=0)
    lane = TR.lane_dir(repo, cfg, "l", create=True)
    sibling = TR.lane_dir(repo, cfg, "other", create=True)
    (sibling / "keep").write_bytes(b"k")
    (lane / "own").write_bytes(b"o")
    (lane / "sub").mkdir()
    (lane / "sub" / "deep").write_bytes(b"d")
    TS.trim(TR.lane_dir(repo, cfg, "l"), cfg)
    assert (sibling / "keep").exists() and lane.is_dir()
    assert (lane / "sub" / "deep").exists()


def test_a_zero_cap_removes_empty_spill_files_and_folders_too(tmp_path):
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    cfg = _cfg(spill_max_bytes=0)
    lane = TR.lane_dir(repo, cfg, "l", create=True)
    (lane / "a-tool-output-empty").write_bytes(b"")
    (lane / "b-tool-output-emptydir").mkdir()
    TS.trim(TR.lane_dir(repo, cfg, "l"), cfg)
    assert not (lane / "a-tool-output-empty").exists()
    assert not (lane / "b-tool-output-emptydir").exists()


def test_a_file_vanishing_while_a_spill_folder_is_sized_does_not_zero_the_folder(
    tmp_path, monkeypatch
):
    d = tmp_path / "x-tool-output-dir"
    d.mkdir()
    (d / "keep").write_bytes(b"k" * 10)
    gone = d / "gone"
    gone.write_bytes(b"g")
    real = Path.lstat

    def lstat(self, *a, **k):
        if self == gone:
            raise FileNotFoundError(str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "lstat", lstat)
    assert TS._size(d) == 10


def test_a_subdirectory_enumeration_error_keeps_the_remaining_spill_size(tmp_path, monkeypatch):
    """Regression for B9a8a4d11dc: one vanished subtree must not zero its siblings."""
    d = tmp_path / "x-tool-output-dir"
    vanished = d / "vanished"
    vanished.mkdir(parents=True)
    (d / "keep").write_bytes(b"k" * 10)
    (vanished / "lost").write_bytes(b"g" * 3)
    real_scandir = os.scandir

    def scandir(path=".", *args, **kwargs):
        if isinstance(path, int):
            return real_scandir(path, *args, **kwargs)
        if Path(path) == vanished:
            raise FileNotFoundError(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    assert TS._size(d) == 10
