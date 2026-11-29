"""Atomic capture return, crash recovery, and recovery-boundary regressions."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_merge_head_race import G, _repo, _run


def test_returning_a_peer_capture_preserves_its_inode_and_metadata(tmp_path, monkeypatch):
    """Protected non-merge output is returned, not copied into a different inode."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._is_merge_output
    alias = tmp_path / "peer-hard-link"
    expected = {}

    def checked(tree, path, result, conflicted, start="HEAD"):
        valid = original(tree, path, result, conflicted, start)
        if valid and path == "code.py":
            (repo / path).write_text("peer replacement with inode metadata\n")
            (repo / path).chmod(0o640)
            os.utime(repo / path, ns=(1_234_567_890_000_000_000, 1_234_567_890_000_000_000))
            os.link(repo / path, alias)
            expected["stat"] = (repo / path).stat()
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", checked)

    _paths, problems = RB._put_back(repo, "item", start)
    after = (repo / "code.py").stat()
    before = expected["stat"]

    assert any("code.py" in problem for problem in problems)
    assert after.st_ino == before.st_ino == alias.stat().st_ino
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_mode == before.st_mode
    assert not list(repo.glob(".ddflow-put-back-*"))


def test_an_interrupt_after_capture_returns_the_entry_before_propagating(tmp_path, monkeypatch):
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def interrupt(*_args, **_kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(RB, "_result_entry", interrupt)

    with pytest.raises(KeyboardInterrupt):
        RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert (repo / "code.py").read_text() == "item\n"
    assert not list(repo.glob(".ddflow-put-back-*"))


def test_put_back_recovers_an_entry_left_by_an_uncatchable_termination(tmp_path):
    """The original relative path is recoverable even without an in-process exception."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    (repo / "code.py").write_text("unique peer bytes captured before a crash\n")
    result = RB._merge_result(repo, start, "item")
    assert result
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem  # capture returned to the caller, then the process "died"

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("code.py" in problem for problem in problems)
    assert (repo / "code.py").read_text() == "unique peer bytes captured before a crash\n"
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


@pytest.mark.parametrize("path", [".gitignore", "nested/.gitignore"])
def test_crash_recovery_restores_root_and_nested_gitignore_captures(tmp_path, path):
    """Scratch ignore metadata cannot collide with, or hide, a captured repository path."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("*.tmp\n")
    _run(repo, "add", "-f", path)
    _run(repo, "commit", "-qm", f"item adds {path}")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target.write_text("unique peer ignore rules\n")

    capture, problem = RB._capture_for_put_back(repo, path, result, False, start)
    assert capture and problem  # a changed peer entry, stranded as if the process now died
    assert not target.exists()

    _paths, problems = RB._put_back(repo, "item", start)

    assert target.read_text() == "unique peer ignore rules\n"
    assert any(path in message for message in problems)
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


def test_recovery_ignores_an_unowned_matching_directory(tmp_path):
    """A name prefix is not ownership evidence, and unknown directories are never deleted."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    unknown = repo / ".ddflow-put-back-notes"
    unknown.mkdir()
    (unknown / "design.md").write_text("not a ddflow capture\n")

    RB._put_back(repo, "item", start)

    assert (unknown / "design.md").read_text() == "not a ddflow capture\n"
    assert not (repo / "design.md").exists()


def test_recovery_ignores_an_unowned_binary_marker_without_reading_it_as_text(tmp_path):
    """Unknown marker bytes/types are not ownership evidence and cannot abort the put-back."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    unknown = repo / ".ddflow-put-back-binary"
    payload = unknown / "payload"
    payload.mkdir(parents=True)
    (unknown / "CAPTURE").write_bytes(b"\xff" * 100_000)
    (payload / "design.md").write_text("unknown large binary marker\n")

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems == []
    assert (payload / "design.md").read_text() == "unknown large binary marker\n"
    assert not (repo / "design.md").exists()


def test_a_suppressed_capture_type_probe_is_not_confirmed_empty_recovery(tmp_path, monkeypatch):
    """A false-looking captured entry is unknown, not permission to delete an empty scratch."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("only known peer bytes\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    real_rglob = Path.rglob
    real_is_file = Path.is_file

    def include_capture(self, *args, **kwargs):
        if self == capture[0] / "payload":
            return iter([capture[1]])
        return real_rglob(self, *args, **kwargs)

    def suppressed_type_probe(self):
        if self == capture[1]:
            return False
        return real_is_file(self)

    monkeypatch.setattr(Path, "rglob", include_capture)
    monkeypatch.setattr(Path, "is_file", suppressed_type_probe)

    _paths, problems = RB._put_back(repo, "item", start)

    assert problems
    if capture[0].exists():
        assert (capture[1]).read_text() == "only known peer bytes\n"
    else:
        assert (repo / "code.py").read_text() == "only known peer bytes\n"


def test_an_unreadable_abandoned_payload_is_retained_not_raised(tmp_path):
    """A denied capture scan is an actionable retained recovery, never an empty cleanup."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("peer capture whose payload becomes unreadable\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    payload = capture[0] / "payload"
    previous_mode = payload.stat().st_mode & 0o777
    payload.chmod(0)
    try:
        try:
            with os.scandir(payload):
                pass
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem or privilege level cannot manufacture directory denial")
        _paths, problems = RB._put_back(repo, "item", start)
    finally:
        payload.chmod(previous_mode)

    assert any(str(capture[0]) in message and "for a person" in message for message in problems)
    assert (capture[1]).read_text() == "peer capture whose payload becomes unreadable\n"


def test_restart_recovery_does_not_steal_a_live_capture(tmp_path, monkeypatch):
    """A concurrent put-back's in-flight capture is not mistaken for a crashed one."""
    import threading

    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    original = RB._capture_for_put_back
    entered = threading.Event()
    release = threading.Event()
    captured = {}

    def pause_live_capture(tree, path, result, conflicted, start):
        capture, problem = original(tree, path, result, conflicted, start)
        if path == "code.py" and not problem and not entered.is_set():
            captured["scratch"] = capture[0]
            entered.set()
            assert release.wait(5)
        return capture, problem

    monkeypatch.setattr(RB, "_capture_for_put_back", pause_live_capture)
    first = threading.Thread(target=lambda: RB._put_back(repo, "item", start))
    first.start()
    assert entered.wait(5)
    try:
        RB._put_back(repo, "item", start)
        live_scratch_survived = captured["scratch"].exists()
    finally:
        release.set()
        first.join(5)

    assert not first.is_alive()
    assert live_scratch_survived


def test_an_unreadable_capture_marker_is_unknown_not_anonymous(tmp_path):
    """Denied ownership evidence names retained recovery instead of silently skipping it."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    (repo / "code.py").write_text("peer bytes behind an unreadable marker\n")
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture and problem
    marker = capture[0] / "CAPTURE"
    previous_mode = marker.stat().st_mode & 0o777
    marker.chmod(0)
    try:
        try:
            marker.read_bytes()
        except PermissionError:
            pass
        else:
            pytest.skip("this filesystem or privilege level cannot manufacture marker denial")
        _paths, problems = RB._put_back(repo, "item", start)
    finally:
        marker.chmod(previous_mode)

    assert any(str(capture[0]) in message and "for a person" in message for message in problems)
    assert (capture[1]).read_text() == "peer bytes behind an unreadable marker\n"


def test_crash_recovery_recreates_a_nested_symlink_parent(tmp_path):
    """The exact link entry can return even after its original parent disappeared."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "item")
    (repo / "nested").mkdir()
    (repo / "nested" / "link").symlink_to("./item-target")
    _run(repo, "add", "nested/link")
    _run(repo, "commit", "-qm", "item adds nested link")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    link = repo / "nested" / "link"
    link.unlink()
    link.symlink_to("./peer-target")

    capture, problem = RB._capture_for_put_back(repo, "nested/link", result, False, start)
    assert capture and problem
    (repo / "nested").rmdir()

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("nested/link" in message for message in problems)
    assert link.is_symlink() and os.readlink(link) == "./peer-target"
    assert capture[0] not in list(repo.glob(".ddflow-put-back-*"))


def test_successful_put_back_reports_capture_cleanup_permission_error(tmp_path, monkeypatch):
    """A real cleanup denial remains an explicit problem after HEAD was restored."""
    if os.name == "nt" or os.geteuid() == 0:
        pytest.skip("directory mode denial requires an unprivileged POSIX process")
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_restore = RB._restore_head_exclusive
    previous_mode = repo.stat().st_mode & 0o777

    def deny_final_scratch_removal(*args):
        problem = real_restore(*args)
        if not problem:
            repo.chmod(0o500)  # the capture contents can go, but its root cannot be unlinked
            probe = repo / ".ddflow-capture-cleanup-mode-probe"
            try:
                probe.mkdir()
            except PermissionError:
                pass
            else:
                repo.chmod(previous_mode)
                probe.rmdir()
                pytest.skip("directory mode denial does not hold for this process")
        return problem

    monkeypatch.setattr(RB, "_restore_head_exclusive", deny_final_scratch_removal)
    try:
        problem = RB._put_back_one(repo, "code.py", result, False, start)
    finally:
        repo.chmod(previous_mode)

    assert "could not remove capture" in problem
    assert "Permission denied" in problem
    assert (repo / "code.py").read_text() == "base\n"
    assert len(list(repo.glob(".ddflow-put-back-*"))) == 1


@pytest.mark.parametrize("payload_kind", ["missing", "regular-file"])
def test_marked_capture_with_a_damaged_payload_is_named_and_retained(tmp_path, payload_kind):
    """Once the marker proves ownership, missing payload evidence is never silently skipped."""
    from ddflow.infra.worktree import _mergeroll as RB

    scratch = tmp_path / ".ddflow-put-back-damaged"
    scratch.mkdir()
    (scratch / RB._CAPTURE_MARKER).write_bytes(RB._CAPTURE_FORMAT)
    if payload_kind == "regular-file":
        (scratch / RB._CAPTURE_PAYLOAD).write_text("not a capture directory\n")

    problem = RB._recover_one_capture(tmp_path, scratch)

    assert "payload" in problem and "for a person" in problem
    assert scratch.is_dir()


def test_capture_cleanup_denial_probe_is_skipped_under_uid_zero(tmp_path, monkeypatch):
    """A privileged process cannot manufacture a mode-bit denial, so the probe must skip."""
    if os.name == "nt":
        pytest.skip("uid-zero mode denial probes are POSIX-specific")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(pytest.skip.Exception):
        test_successful_put_back_reports_capture_cleanup_permission_error(tmp_path, monkeypatch)


def test_capture_cleanup_denial_probe_detects_capability_bypass(tmp_path, monkeypatch):
    """A successful directory-create probe must skip even without uid 0."""
    if os.name == "nt":
        pytest.skip("directory mode denial capability probes are POSIX-specific")
    monkeypatch.setattr(os, "geteuid", lambda: 1001)
    probe_name = ".ddflow-capture-cleanup-mode-probe"
    real_mkdir = Path.mkdir

    def permitted_probe_mkdir(path, *args, **kwargs):
        if path.name != probe_name:
            return real_mkdir(path, *args, **kwargs)
        mode = path.parent.stat().st_mode & 0o777
        path.parent.chmod(0o700)
        real_mkdir(path, *args, **kwargs)
        path.parent.chmod(mode)

    monkeypatch.setattr(Path, "mkdir", permitted_probe_mkdir)
    with pytest.raises(pytest.skip.Exception):
        test_successful_put_back_reports_capture_cleanup_permission_error(tmp_path, monkeypatch)
