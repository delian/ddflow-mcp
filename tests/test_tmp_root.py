"""The project-local temp root (TMP-root, D-project-local-tmp-2026-11-23).

ddflow-made temp data lives under ``<project>/.ddflow/local/tmp/<lane>/`` (mode 0700): the one
helper (`services.tmproot`) resolves it, `fsio` routes every scratch door through it for the
length of a command, and every child gets ``TMPDIR`` (and pytest's ``PYTEST_DEBUG_TEMPROOT``)
from it. The system temp is used only when the operator opts in.
"""

from __future__ import annotations

import ast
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

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = True  # scans the whole package source: no import closure reaches it (Bf3cadcc85c)


def _cfg(**knobs) -> Config:
    cfg = Config()
    for k, v in knobs.items():
        setattr(cfg.tmp, k, v)
    return cfg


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


# -- bounded ------------------------------------------------------------------------------


def test_a_lane_past_max_bytes_is_refused_naming_its_largest_subdirectories(tmp_path):
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=1000)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    for name, size in (("big", 900), ("mid", 300), ("small", 10)):
        (lane / name).mkdir()
        (lane / name / "f").write_bytes(b"x" * size)
    with pytest.raises(TR.TmpError) as e:
        TR.ensure_room(repo, cfg, "me")
    msg = str(e.value)
    assert "1000" in msg and msg.index("big") < msg.index("mid") and "[tmp].max_bytes" in msg
    TR.ensure_room(repo, _cfg(max_bytes=5000), "me")  # under the cap: fine


def test_a_scan_that_hit_its_file_cap_is_refused_not_trusted(tmp_path, monkeypatch):
    """A folder with more files than the scan counts is over any cap it can prove: a partial sum
    under the cap must not wave a launch through."""
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**9)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    for i in range(5):
        (lane / f"f{i}").write_bytes(b"x")
    monkeypatch.setattr(TR, "SCAN_MAX_FILES", 3)
    monkeypatch.setattr(TR, "usage", lambda p, **k: TR.Usage(3, 3, True, ()))
    with pytest.raises(TR.TmpError) as e:
        TR.ensure_room(repo, cfg, "me")
    assert "more than 3 files" in str(e.value)
    assert TR.report(repo, cfg, "me")["over"] is True


def test_the_report_names_root_lane_bytes_cap_and_whether_it_is_over(tmp_path):
    repo = tmp_path / "proj"
    lane = TR.lane_dir(repo, _cfg(), "me", create=True)
    (lane / "f").write_bytes(b"x" * 10)
    rep = TR.report(repo, _cfg(max_bytes=5), "me")
    assert rep["lane_dir"] == str(lane) and rep["bytes"] == 10 and rep["over"] is True
    assert rep["cap"] == 5 and rep["system"] is False


def _small_scan(monkeypatch, limit: int) -> None:
    measure = TR.usage

    def bounded(path, **kwargs):
        kwargs.pop("max_files", None)
        return measure(path, max_files=limit, **kwargs)

    monkeypatch.setattr(TR, "usage", bounded)


def _invocation(run: Path, worker: str, name: str) -> Path:
    return run / worker / name if worker else run / name


def test_report_uses_the_existing_truncated_projection_for_measurement_errors(
    tmp_path, monkeypatch
):
    repo = tmp_path / "proj"
    monkeypatch.setattr(TR, "usage", lambda *_a, **_kw: TR.Usage(files=2, error="unreadable"))
    result = TR.report(repo, _cfg(max_bytes=1000), "me")
    assert result["truncated"] is True and result["over"] is True
    assert "error" not in result, "declared CLI/MCP payload tuples keep their existing schema"


def test_retained_pytest_invocations_share_the_byte_cap_not_one_flat_file_budget(
    tmp_path, monkeypatch
):
    """B4350881246: a retained suite has many independent TempPathFactory invocation roots;
    their files all count, but they do not add up to one fictitious overloaded invocation."""
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=16)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    run = lane / "pytest-of-user" / "pytest-7"
    for worker, name, nested in (
        ("popen-gw0", "test_first0", ".ddflow/local/tmp/lane/repository/fixture"),
        ("", "test_second0", "another/application/repository"),
    ):
        root = _invocation(run, worker, name) / nested
        root.mkdir(parents=True)
        for i in range(2):
            (root / f"f{i}").write_bytes(b"xy" * 2)

    seen: list[Path] = []
    real_iterdir = Path.iterdir

    def tracking(path):
        seen.append(Path(path))
        return real_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", tracking)
    _small_scan(monkeypatch, 3)
    first = TR.report(repo, cfg, "me")
    assert first["files"] == 4 and first["bytes"] == 16
    assert first["truncated"] is False and first["over"] is False
    assert len(seen) == len(set(seen)), "one explicit measurement never re-walks a directory"

    seen.clear()
    assert TR.report(repo, cfg, "me")["files"] == 4  # repeated, fixed-point measurement
    assert len(seen) == len(set(seen))
    extra = run / "popen-gw0" / "test_first0" / "new-after-first-scan"
    extra.write_bytes(b"z")
    changed = TR.report(repo, _cfg(max_bytes=17), "me")
    assert changed["files"] == 5 and changed["bytes"] == 17  # no stale global cache
    with pytest.raises(TR.TmpError, match="past"):
        TR.ensure_room(repo, cfg, "me")


def test_one_invocation_or_an_unrelated_tree_over_the_file_guard_still_refuses(
    tmp_path, monkeypatch
):
    _small_scan(monkeypatch, 3)
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**6)
    relative_roots = (
        Path("pytest-of-user/pytest-1/popen-gw2/test_overload0"),
        Path("ordinary/test_just_a_name"),
    )
    for index, relative in enumerate(relative_roots):
        lane = TR.lane_dir(repo, cfg, f"me{index}", create=True)
        root = lane / relative
        root.mkdir(parents=True)
        for i in range(4):
            (root / f"f{i}").write_bytes(b"x")
        got = TR.usage(lane, max_files=3)
        assert got.truncated is True and got.files < 4
        with pytest.raises(TR.TmpError, match="could not be measured"):
            TR._check(lane, "me", int(cfg.tmp.max_bytes))


def test_pytest_current_link_is_a_typed_alias_not_another_test_invocation(tmp_path):
    """TempPathFactory publishes this link itself; only its numbered real directory owns files."""
    lane = TR.lane_dir(tmp_path / "proj", _cfg(), "me", create=True)
    worker = lane / "pytest-of-user" / "pytest-3" / "popen-gw0"
    numbered = worker / "test_example0" / "nested"
    numbered.mkdir(parents=True)
    (numbered / "fixture").write_bytes(b"x" * 8)
    # pytest links to the absolute numbered path, not a path outside its private tree.
    (worker / "test_examplecurrent").symlink_to(worker / "test_example0", target_is_directory=True)
    truncated = worker / "test_initialize_with_2025_11_20"
    truncated.mkdir()
    (truncated / "fixture").write_bytes(b"y" * 4)
    # Long names lose a different number of characters when pytest adds their numeric index.
    (worker / "test_initialize_with_2025_11_2current").symlink_to(
        truncated, target_is_directory=True
    )
    copied = worker / "test_copiedcurrent"
    copied.mkdir()
    (copied / "plain-directory-not-a-link").write_bytes(b"zz")

    got = TR.usage(lane)
    assert got.bytes == 14 and got.files == 3
    assert got.error == "" and got.truncated is False


def test_nested_fixture_repository_alias_is_not_reclassified_as_lane_invocation(tmp_path):
    lane = TR.lane_dir(tmp_path / "proj", _cfg(), "me", create=True)
    outer = lane / "pytest-of-user" / "pytest-3" / "test_outer0"
    nested = outer / "fixture-repository" / "pytest-of-user" / "pytest-3" / "popen-gw0"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").write_bytes(b"x" * 100)
    nested.mkdir(parents=True)
    (nested / "test_alias0").symlink_to(outside, target_is_directory=True)
    (nested / "test_escapecurrent").symlink_to(outside / "test_escape0", target_is_directory=True)

    got = TR.usage(lane)
    assert got.error == ""
    assert got.bytes == 0 and got.files == 0
    assert (outside / "private").read_bytes() == b"x" * 100


def test_a_dangling_pytest_current_alias_is_ignored_after_cleanup(tmp_path):
    lane = TR.lane_dir(tmp_path / "proj", _cfg(), "me", create=True)
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**6)
    current = lane / "pytest-of-user" / "pytest-3"
    worker = current / "popen-gw0"
    worker.mkdir(parents=True)
    (worker / "test_retainedcurrent").symlink_to(
        worker / "test_retained9", target_is_directory=True
    )

    got = TR.usage(lane)
    assert got.error == ""
    assert got.bytes == 0 and got.files == 0
    assert (worker / "test_retainedcurrent").resolve(strict=False).is_relative_to(lane.resolve())
    TR.ensure_room(repo, cfg, "me")
    end = TR.finish_pytest_run(repo, cfg, current, green=True, now=1e9)
    assert end.removed == ("pytest-3",)
    assert not current.exists() and not current.is_symlink()
    assert TR.report(repo, cfg, "me")["over"] is False
    assert TR.usage(lane).error == ""


@pytest.mark.parametrize(
    ("kind", "admitted"),
    [
        ("sibling-missing", True),
        ("sibling-dir", True),
        ("sibling-file", False),
        ("sibling-symlink", False),
        ("external-dir", False),
        ("external-missing", False),
    ],
)
def test_only_a_direct_sibling_current_alias_gets_the_dangling_exemption(tmp_path, kind, admitted):
    """The stale-target exemption never relocates the target base or admits another alias."""
    lane = TR.lane_dir(tmp_path / "proj", _cfg(), "me", create=True)
    worker = lane / "pytest-of-user" / "pytest-3" / "popen-gw0"
    worker.mkdir(parents=True)
    outside = tmp_path / "outside"
    target = (
        outside / "test_retained9" if kind.startswith("external") else worker / "test_retained9"
    )
    if kind in {"sibling-dir", "external-dir"}:
        target.mkdir(parents=True)
        (target / "private").write_bytes(b"x" * 16)
    elif kind == "sibling-file":
        target.write_bytes(b"not a directory")
    elif kind == "sibling-symlink":
        outside.mkdir()
        target.symlink_to(outside, target_is_directory=True)
    alias = worker / "test_retainedcurrent"
    alias.symlink_to(target, target_is_directory=True)

    resolved = alias.resolve(strict=False)
    assert resolved.is_relative_to(lane.resolve()) is (
        kind in {"sibling-missing", "sibling-dir", "sibling-file"}
    )
    assert TR._pytest_current_alias(alias) is admitted
    got = TR.usage(lane)
    assert (got.error == "") is admitted
    if not admitted:
        assert got.error == "could not read an aliased pytest invocation root"
        if kind != "sibling-file":
            assert got.bytes == 0 and got.files == 0


def test_an_aliased_lane_root_remains_an_external_alias_error(tmp_path):
    real = tmp_path / "real-lane"
    worker = real / "pytest-of-user" / "pytest-3" / "popen-gw0"
    worker.mkdir(parents=True)
    (worker / "fixture").write_bytes(b"private")
    alias = tmp_path / "lane-alias"
    alias.symlink_to(real, target_is_directory=True)
    assert alias.resolve(strict=False) == real.resolve()

    got = TR.usage(alias)
    assert got.error == "could not read an aliased pytest invocation root"
    assert got.bytes == 0 and got.files == 0
    assert (worker / "fixture").read_bytes() == b"private"


def test_a_scoped_test_directory_alias_fails_closed_and_no_symlink_is_followed(tmp_path):
    repo = tmp_path / "proj"
    cfg = _cfg(max_bytes=10**6)
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    run = lane / "pytest-of-user" / "pytest-3" / "popen-gw0"
    run.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private").write_bytes(b"x" * 100)
    (run / "test_alias0").symlink_to(outside, target_is_directory=True)
    escaped = outside / "test_escape0"
    escaped.mkdir()
    (escaped / "private-too").write_bytes(b"y" * 100)
    (run / "test_escapecurrent").symlink_to(escaped, target_is_directory=True)
    (lane / "ordinary-link").symlink_to(outside / "private")

    got = TR.usage(lane)
    assert got.error and "alias" in got.error
    assert got.bytes == 0 and got.files == 0, "no ordinary or scoped link is followed"
    assert (outside / "private").read_bytes() == b"x" * 100
    with pytest.raises(TR.TmpError, match="could not be measured"):
        TR.ensure_room(repo, cfg, "me")


def test_a_malformed_unreadable_or_racy_root_is_unavailable_not_empty(tmp_path, monkeypatch):
    malformed = tmp_path / "not-a-directory"
    malformed.write_bytes(b"content")
    got = TR.usage(malformed)
    assert got.error and got.files == 0
    with pytest.raises(TR.TmpError, match="could not be measured"):
        TR._check(malformed, "me", 1000)

    real_iterdir = Path.iterdir
    for error in (PermissionError(13, "denied"), FileNotFoundError(2, "raced away")):
        lane = tmp_path / f"lane-{type(error).__name__}"
        nested = lane / "pytest-of-user" / "pytest-1"
        nested.mkdir(parents=True)

        def failed(path, *, error=error, nested=nested):
            if Path(path) == nested:
                raise error
            return real_iterdir(path)

        monkeypatch.setattr(Path, "iterdir", failed)
        got = TR.usage(lane)
        assert got.error and "read" in got.error
        assert str(lane) not in got.error and str(nested) not in got.error
        with pytest.raises(TR.TmpError, match="could not be measured"):
            TR._check(lane, "me", 1000)
        monkeypatch.undo()


def test_a_directory_that_changes_mid_walk_is_not_a_passing_snapshot(tmp_path, monkeypatch):
    root = tmp_path / "lane"
    root.mkdir()
    (root / "existing").write_bytes(b"data")
    real_iterdir = Path.iterdir
    measurements = 0

    def mutate_after_first_entry(path):
        def entries():
            nonlocal measurements
            armed = True  # _check measures again: arm independently for that second scan too.
            for entry in real_iterdir(path):
                yield entry
                if path == root and armed:
                    armed = False
                    measurements += 1
                    # A new directory changes st_nlink even on coarse-timestamp filesystems.
                    (root / f"created-during-measurement-{measurements}").mkdir()

        return entries()

    monkeypatch.setattr(Path, "iterdir", mutate_after_first_entry)
    got = TR.usage(root)
    assert measurements == 1 and got.error and "changed" in got.error
    with pytest.raises(TR.TmpError, match="could not be measured"):
        TR._check(root, "me", 1000)
    assert measurements == 2


def test_measurement_failures_never_authorize_cache_or_run_removal(tmp_path, monkeypatch):
    repo = tmp_path / "proj"
    cfg = _cfg()
    lane = TR.lane_dir(repo, cfg, "me", create=True)
    cache = TR.shared_root(repo, cfg) / "cache" / "uv"
    cache.mkdir(parents=True)
    cached = cache / "wheel"
    cached.write_bytes(b"keep")
    current = lane / "pytest-of-user" / "pytest-9"
    current.mkdir(parents=True)
    retained = current / "failure-evidence"
    retained.write_bytes(b"keep")
    monkeypatch.setattr(TR, "usage", lambda *_a, **_kw: TR.Usage(error="unreadable"))

    with pytest.raises(TR.TmpError, match="could not be measured"):
        TR.trim_cache(repo, cfg)
    end = TR.finish_pytest_run(repo, cfg, current, green=True, now=1e9)
    assert "could not be measured" in end.skipped
    assert cached.read_bytes() == b"keep" and retained.read_bytes() == b"keep"


# -- the wiring ---------------------------------------------------------------------------


def test_a_cli_command_runs_inside_the_scope_and_leaves_it_after(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "work", "tmp", "--agent", "lane-x")
    assert code == 0, (out, err)
    assert str(repo / ".ddflow" / "local" / "tmp" / "lane-x") in out
    assert tempfile.tempdir is None or "lane-x" not in str(tempfile.tempdir)


def test_the_ci_scratch_tree_is_made_in_the_lane_dir(repo):
    from ddflow.services.ci import scratch as S

    run_cli(repo, "init")
    cfg = Config.load(repo)
    with TR.active(repo, cfg, "me"):
        with S.merge_tree(repo, "HEAD", "") as (tree, fail):
            assert tree is not None, fail
            assert Path(tree).parent == repo / ".ddflow" / "local" / "tmp" / "me"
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
    assert env["TMPDIR"] == str(repo / ".ddflow" / "local" / "tmp" / "lane-3")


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
