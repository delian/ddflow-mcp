"""Protected-capture setup, native descriptors, process umask, and close failures."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_merge_head_race import G, _repo, _run


def test_capture_never_reuses_or_removes_a_preexisting_peer_scratch(tmp_path, monkeypatch):
    """A name reservation race cannot turn somebody else's directory into capture state."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    peer = repo / ".ddflow-put-back-peer"
    peer.mkdir()
    (peer / "notes.txt").write_text("pre-existing peer data\n")
    peer.chmod(0o700)
    monkeypatch.setattr(RB.RFS, "unused_dir", lambda *_args: peer)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert "could not create protected capture" in problem
    assert (peer / "notes.txt").read_text() == "pre-existing peer data\n"
    if os.name != "nt":
        assert peer.stat().st_mode & 0o777 == 0o700
    assert list(peer.iterdir()) == [peer / "notes.txt"]
    assert (repo / "code.py").read_text() == "item\n"


def test_capture_permission_failure_is_explicit_without_unsafe_cleanup(tmp_path, monkeypatch):
    """A failed fresh setup is named, never removed through a replaceable pathname."""
    if os.name == "nt":
        pytest.skip("POSIX directory permission denial is required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-denied"

    def denied(_fd):
        raise PermissionError("directory permissioning unsupported")

    monkeypatch.setattr(RB, "_chmod_capture_fd", denied)
    with pytest.raises(PermissionError, match="unsupported") as caught:
        RB._new_capture_dir(candidate)

    assert candidate.exists()
    assert any("automatic removal" in note for note in caught.value.__notes__)


def test_capture_permissioning_never_chmods_a_replacement_symlink_target(tmp_path, monkeypatch):
    """The chmod retains its opened directory even if a peer replaces its pathname."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and symlink mode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-race"
    moved = tmp_path / "moved-capture"
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "notes.txt").write_text("peer target must stay private\n")
    victim.chmod(0o750)
    real_open = os.open
    swapped = []

    def open_then_replace(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.symlink_to(victim, target_is_directory=True)
            swapped.append((candidate, moved))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the descriptor-to-chmod replacement window was not exercised"
    assert victim.stat().st_mode & 0o777 == 0o750
    assert (victim / "notes.txt").read_text() == "peer target must stay private\n"
    assert moved.is_dir()


def test_capture_permissioning_never_chmods_a_preopen_directory_replacement(tmp_path, monkeypatch):
    """A peer directory swapped in before open is rejected before its mode can change."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-before-open"
    moved = tmp_path / "moved-capture"
    real_open = os.open
    swapped = []

    def replace_then_open(path, *args, **kwargs):
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)
            swapped.append((candidate, moved))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", replace_then_open)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the pre-open directory replacement window was not exercised"
    assert candidate.stat().st_mode & 0o777 == 0o750
    assert list(candidate.iterdir()) == []
    assert moved.is_dir()


def test_capture_dir_is_owner_readable_and_private_under_umask0400(tmp_path):
    """The descriptor path applies exactly 0700 and permits an immediate directory read."""
    if os.name == "nt":
        pytest.skip("POSIX mode and umask semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-private"
    before = os.umask(0o400)
    try:
        RB._new_capture_dir(candidate)
    finally:
        os.umask(before)

    assert candidate.stat().st_mode & 0o777 == 0o700
    with os.scandir(candidate) as entries:
        assert list(entries) == []


def test_capture_creation_without_execute_only_open_uses_process_local_umask(tmp_path, monkeypatch):
    """Portable creation never changes the parent's or another thread's umask."""
    if os.name == "nt":
        pytest.skip("POSIX process umask semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    candidate = tmp_path / ".ddflow-put-back-fallback"
    before = os.umask(0o400)
    observed = []
    real_umask = os.umask
    try:
        with monkeypatch.context() as observed_umask:
            observed_umask.setattr(
                os, "umask", lambda mask: observed.append(mask) or real_umask(mask)
            )
            RB._new_capture_dir(candidate)
        active_mask = os.umask(before)
        os.umask(active_mask)
    finally:
        os.umask(before)

    assert observed == []
    assert active_mask == 0o400
    assert candidate.stat().st_mode & 0o777 == 0o700


def test_capture_fallback_rejects_a_directory_replaced_after_child_creation(tmp_path, monkeypatch):
    """The child's inode evidence, not a peer's matching mode, admits fallback creation."""
    if os.name == "nt":
        pytest.skip("POSIX process umask and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    for option in ("O_PATH", "O_EXEC", "O_SEARCH"):
        monkeypatch.delattr(os, option, raising=False)
    candidate = tmp_path / ".ddflow-put-back-fallback-race"
    moved = tmp_path / "moved-fallback-capture"
    real_run = RB.P.run
    swapped = []

    def create_then_replace(*args, **kwargs):
        result = real_run(*args, **kwargs)
        if not swapped:
            candidate.rename(moved)
            candidate.mkdir(mode=0o700)
            swapped.append((candidate, moved))
        return result

    monkeypatch.setattr(RB.P, "run", create_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the post-child fallback replacement window was not exercised"
    assert candidate.is_dir() and moved.is_dir()


def test_capture_permission_failure_preserves_an_empty_peer_replacement(tmp_path, monkeypatch):
    """Identity failure is never permission to rmdir the peer's replacement directory."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    from ddflow.infra.worktree import _mergeroll as RB

    candidate = tmp_path / ".ddflow-put-back-empty-race"
    moved = tmp_path / "moved-capture"
    real_open = os.open
    swapped = []

    def open_then_replace(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if Path(path) == candidate and not swapped:
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)  # a peer's new, empty directory, not our inode
            swapped.append((candidate, moved, candidate.stat().st_ino))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace)
    with pytest.raises(OSError, match="replaced"):
        RB._new_capture_dir(candidate)

    assert swapped, "the empty-directory replacement window was not exercised"
    assert candidate.is_dir() and not candidate.is_symlink()
    assert list(candidate.iterdir()) == []
    assert candidate.stat().st_mode & 0o777 == 0o750
    assert candidate.stat().st_ino == swapped[0][2]
    assert moved.is_dir()


def test_capture_setup_failure_preserves_a_replaced_payload_tree(tmp_path, monkeypatch):
    """Caller cleanup must not recursively remove a replacement it did not create."""
    if os.name == "nt":
        pytest.skip("POSIX directory descriptors and inode semantics are required")
    if not any(getattr(os, name, None) for name in ("O_PATH", "O_EXEC", "O_SEARCH")):
        pytest.skip("this caller-level replacement uses the descriptor creation seam")
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_open = os.open
    replaced = []

    def open_then_replace_payload(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        candidate = Path(path) if isinstance(path, (str, os.PathLike)) else None
        if (
            candidate is not None
            and candidate.name == RB._CAPTURE_PAYLOAD
            and candidate.parent.name.startswith(".ddflow-put-back-")
            and not replaced
        ):
            moved = candidate.with_name("moved-payload")
            candidate.rename(moved)
            candidate.mkdir()
            candidate.chmod(0o750)
            (candidate / "peer.txt").write_text("peer payload survives\n")
            (candidate / "peer.txt").chmod(0o600)
            replaced.append((candidate, moved))
        return fd

    monkeypatch.setattr(os, "open", open_then_replace_payload)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert capture is None and "could not create protected capture" in problem
    assert replaced, "the caller-level payload replacement was not exercised"
    peer = replaced[0][0]
    assert (peer / "peer.txt").read_text() == "peer payload survives\n"
    assert peer.stat().st_mode & 0o777 == 0o750

    _paths, _problems = RB._put_back(repo, "item", start)

    assert (peer / "peer.txt").read_text() == "peer payload survives\n"
    assert not (repo / "peer.txt").exists()


def test_final_marker_failure_returns_the_captured_entry(tmp_path, monkeypatch):
    """A move followed by finalization failure restores the entry before reporting."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    real_write = RB.RFS.atomic_write

    def fail_final_marker(path, data, *args, **kwargs):
        if Path(path).name == RB._CAPTURE_MARKER and data == RB._CAPTURE_FORMAT:
            raise OSError(28, "capture marker filesystem full")
        return real_write(path, data, *args, **kwargs)

    monkeypatch.setattr(RB.RFS, "atomic_write", fail_final_marker)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)

    assert capture is None and "could not finalize" in problem
    assert (repo / "code.py").read_text() == "item\n"
    assert list(repo.glob(".ddflow-put-back-*")) == []


def test_failed_move_is_an_explicit_pending_capture_not_empty_recovery(tmp_path, monkeypatch):
    """When no entry was captured, recovery retains and names the pending tree."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result

    def denied(_src, _dst):
        raise PermissionError("capture move denied")

    monkeypatch.setattr(RB, "move_path_nofollow", denied)
    capture, problem = RB._capture_for_put_back(repo, "code.py", result, False, start)
    assert capture is None and "could not capture" in problem
    scratch = next(repo.glob(".ddflow-put-back-*"))

    problems = RB._recover_captures(repo)

    assert any("incomplete" in message and str(scratch) in message for message in problems)
    assert scratch.is_dir()
    assert not (scratch / RB._CAPTURE_PAYLOAD / "code.py").exists()


def test_regular_symlink_representation_disappearance_is_a_named_problem(tmp_path, monkeypatch):
    """A read-race in core.symlinks=false cannot abort restoration of the other paths."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    (repo / "setup.ps1").symlink_to("./base.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "main adds a symlink")
    _run(repo, "checkout", "-q", "item")
    _run(repo, "merge", "-q", "main", "-m", "sync the shared symlink")
    (repo / "setup.ps1").unlink()
    (repo / "setup.ps1").symlink_to("./item.ps1")
    _run(repo, "add", "setup.ps1")
    _run(repo, "commit", "-qm", "item changes the symlink")
    _run(repo, "checkout", "-q", "main")
    assert G.run(repo, "config", "--bool", "core.symlinks", "false").ok
    _run(repo, "checkout", "-q", "item")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target = repo / "setup.ps1"
    captured = {}
    real_move = RB.move_path_nofollow
    real_read = Path.read_bytes
    real_open = os.open

    def note_capture(source, destination):
        real_move(source, destination)
        if Path(source) == target:
            captured["path"] = Path(destination)

    def disappear_at_path_read(file):
        if file == captured.get("path"):
            file.unlink()
        return real_read(file)

    def disappear_at_fd_open(file, flags, *args, **kwargs):
        saved = captured.get("path")
        if (
            saved is not None
            and kwargs.get("dir_fd") is not None
            and Path(file).name == saved.name
            and saved.exists()
        ):
            saved.unlink()
        return real_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(RB, "move_path_nofollow", note_capture)
    monkeypatch.setattr(Path, "read_bytes", disappear_at_path_read)
    monkeypatch.setattr(os, "open", disappear_at_fd_open)

    _paths, problems = RB._put_back(repo, "item", start)

    assert any("setup.ps1" in problem and "for a person" in problem for problem in problems)
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "new.py").exists()


def test_capture_descriptor_close_error_cannot_delete_captured_peer_bytes(tmp_path, monkeypatch):
    """A close error after rename must not turn a successful capture into data loss."""
    from ddflow.adapters import fs as adapter
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    result = RB._merge_result(repo, start, "item")
    assert result
    target = repo / "code.py"
    real_is_merge_output = RB._is_merge_output

    def replace_after_validation(tree, path, outcome, conflicted, start="HEAD"):
        valid = real_is_merge_output(tree, path, outcome, conflicted, start)
        if valid and path == "code.py":
            target.write_text("unique peer bytes across close failure\n")
        return valid

    monkeypatch.setattr(RB, "_is_merge_output", replace_after_validation)
    real_rename = adapter.os.rename
    real_close = adapter.os.close
    renamed = False
    failed = False

    def observed_rename(*args, **kwargs):
        nonlocal renamed
        real_rename(*args, **kwargs)
        renamed = True

    def close_after_capture(fd):
        nonlocal failed
        if renamed and not failed:
            failed = True
            real_close(fd)
            raise OSError("injected close failure after capture")
        real_close(fd)

    monkeypatch.setattr(adapter.os, "rename", observed_rename)
    monkeypatch.setattr(adapter.os, "close", close_after_capture)

    problem = RB._put_back_one(repo, "code.py", result, False, start)

    assert failed, "the post-rename close fault was never exercised"
    assert problem
    assert target.read_text() == "unique peer bytes across close failure\n"
    assert list(repo.glob(".ddflow-put-back-*")) == []
