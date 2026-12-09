"""The project-local temp root is bounded: size and file caps, aliases, failed measurements.

Split from `test_tmp_root`, which keeps the resolution, the scope, the children and the wiring.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_tmp_root import _cfg

from ddflow.services import tmproot as TR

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
    assert result["truncated"] is True and result["unmeasured"] == "unreadable"
    assert result["over"] is False  # B-control-lane-tmp-regrows-over-cap: no size, no OVER CAP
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
        warnings: list[str] = []
        if isinstance(error, FileNotFoundError):  # a vanished directory is a race: best effort
            TR._check(lane, "me", 1000, warnings)
            assert warnings and "changed while it was measured" in warnings[0]
        else:  # an unreadable one is not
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
    assert measurements == 1 and got.error and "changed" in got.error  # strict reading
    warnings: list[str] = []
    TR._check(root, "me", 1000, warnings)  # admission is best effort: said, not refused
    assert measurements == 2 and warnings and "lane me" in warnings[0]
    with pytest.raises(TR.TmpError, match="past"):  # still bounded: the bytes it saw count
        TR._check(root, "me", 1)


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
