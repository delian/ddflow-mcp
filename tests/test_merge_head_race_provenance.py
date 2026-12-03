"""Bc803dd965d: merge rollback requires lineage joined before Git's first stage write."""

from test_merge_head_race import RACE, _join, _put_back, _repo, _run

from ddflow.config import Config
from ddflow.infra import git as G
from ddflow.infra import worktree as W
from ddflow.infra.worktree import _merge as M
from ddflow.infra.worktree import _merge_provenance as MP


def test_preobservation_same_source_replacement_survives(tmp_path, monkeypatch):
    """A peer restart before the first post-attempt observation is never this attempt's."""
    repo = _repo(tmp_path)
    real = W.git
    replaced = []

    def fail_after_peer_restarts(where, *args, **kw):
        if args[:3] == ("merge", "--no-ff", "-m"):
            staged = real(where, "merge", "--no-ff", "--no-commit", "item")
            assert staged.ok, staged.err
            assert real(repo, "merge", "--quit").ok
            assert real(repo, "reset", "--merge").ok
            restarted = real(repo, "merge", "--no-ff", "--no-commit", "item")
            assert restarted.ok, restarted.err
            replaced.append(restarted)
            return G.GitResult(128, "", RACE)
        return real(where, *args, **kw)

    monkeypatch.setattr(W, "git", fail_after_peer_restarts)

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert replaced
    assert not r.ok and "is as it was" not in r.err
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").exists()


def test_unprovenanced_put_back_cannot_adopt_a_restarted_manual_merge(tmp_path):
    """Entry measurements are not provenance: an unknown ongoing manual merge stays intact."""
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok
    assert G.run(repo, "merge", "--quit").ok
    assert G.run(repo, "reset", "--merge").ok
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    paths, problems = MP._put_back(repo, "item", start)

    assert paths == [] and problems
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").exists()


def test_duplicate_settled_attempt_lines_are_an_ambiguous_rid(tmp_path):
    """Even two identical settled records cannot vote their way into authorization."""
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    message = repo / ".git" / "MERGE_MSG"
    line = next(line for line in message.read_text().splitlines() if "ddflow-merge-attempt" in line)
    message.write_text(f"{message.read_text().rstrip()}\n{line}\n")

    paths, problems = MP._put_back(
        repo, "item", start, provenance=MP._observe_merge_attempt(repo, "", "item")
    )

    assert paths == [] and problems
    assert "ambiguous" in problems[0]
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").exists()


def test_lock_release_error_survives_invalid_lineage_during_drop(tmp_path, monkeypatch):
    """A no-longer-owned result cannot hide a lock its finally block failed to release."""
    from ddflow.infra.worktree import _mergeroll as RB

    monkeypatch.setattr(RB, "_put_back_one", lambda *args, **kwargs: "")
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    lock = repo / ".git" / "index.lock"
    real_current = MP._current
    real_release = MP._release_lock_file

    def invalid_only_when_index_is_locked(tree, provenance):
        return False if lock.exists() else real_current(tree, provenance)

    def fail_index_release(location):
        if location == lock:
            raise OSError("EIO releasing owned test index lock")
        real_release(location)

    monkeypatch.setattr(MP, "_current", invalid_only_when_index_is_locked)
    monkeypatch.setattr(MP, "_release_lock_file", fail_index_release)

    _paths, problems = _put_back(repo, "item", start)

    assert any("lineage changed" in problem for problem in problems)
    assert any("EIO releasing owned test index lock" in problem for problem in problems), problems
    assert lock.exists(), "fixture failed to demonstrate the undisclosed leftover lock"
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok


def test_transient_index_lock_gets_one_bounded_retry(tmp_path, monkeypatch):
    """A momentary Git index transaction cannot permanently strand a validated merge."""
    from ddflow.adapters.fakes.clock import FakeClock
    from ddflow.infra import fsio as RFS
    from ddflow.infra.worktree import _mergeroll as RB

    monkeypatch.setattr(RB, "_put_back_one", lambda *args, **kwargs: "")

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    lock = repo / ".git" / "index.lock"
    lock.write_bytes(b"")
    real_lock_write = RFS.atomic_write
    attempts = []
    clock = FakeClock()

    def release_for_second_attempt(path, data, **kwargs):
        if path == lock:
            attempts.append(path)
            if len(attempts) == 2:
                lock.unlink()
        return real_lock_write(path, data, **kwargs)

    monkeypatch.setattr(MP, "CLOCK", clock)
    monkeypatch.setattr(RFS, "atomic_write", release_for_second_attempt)

    paths, problems = _put_back(repo, "item", start)

    assert len(attempts) == 2 and clock.slept
    assert problems == [] and set(paths) == {"code.py", "new.py"}
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert not lock.exists()
    assert (repo / "code.py").read_text() == "item\n"


def test_check_to_unlink_is_serialized_against_real_git_restart(tmp_path, monkeypatch):
    """The final validation-to-removal window needs Git's actual index transaction lock."""
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    real_unlink = MP._unlink_validated_merge_head
    lock_blocked = False
    peer_marker_after = None

    def restart_between_check_and_unlink(location):
        nonlocal lock_blocked, peer_marker_after
        reset = G.run(repo, "reset", "--merge")
        lock_blocked = not reset.ok
        if reset.ok:
            restarted = G.run(repo, "merge", "--no-ff", "--no-commit", "item")
            assert restarted.ok, restarted.err
        real_unlink(location)
        peer_marker_after = G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok

    monkeypatch.setattr(MP, "_unlink_validated_merge_head", restart_between_check_and_unlink)

    paths, problems = _put_back(repo, "item", start)

    assert lock_blocked, (
        f"peer restart entered the delete window; marker survives={peer_marker_after}"
    )
    assert problems == [] and set(paths) == {"code.py", "new.py"}
    assert peer_marker_after is False
    assert (repo / "code.py").read_text() == "base\n"


def test_restart_after_capture_is_rejected_at_the_locked_index_commit(tmp_path, monkeypatch):
    """Capture authorization alone cannot carry into the later locked index mutation."""
    from ddflow.infra.worktree import _mergeroll as RB

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    original_capture = RB._capture_for_put_back

    def restart_after_capture(tree, path, result, conflicted, start, **kwargs):
        capture, problem = original_capture(tree, path, result, conflicted, start, **kwargs)
        if path == "code.py" and not problem:
            assert G.run(repo, "reset", "--merge").ok
            restarted = G.run(repo, "merge", "--no-ff", "--no-commit", "item")
            assert restarted.ok, restarted.err
        return capture, problem

    monkeypatch.setattr(RB, "_capture_for_put_back", restart_after_capture)

    _paths, problems = _put_back(repo, "item", start)

    assert any("lineage changed at the index lock" in problem for problem in problems), problems
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "item\n"
    assert (repo / "new.py").read_text() == "added by the item\n"
    assert list(repo.glob(".ddflow-put-back-*")), "captured original bytes were discarded"


def test_same_source_replacement_after_a_truthful_join_invalidates_it(tmp_path):
    """The first candidate and durable comparison include token plus distinct path identities."""
    from test_merge_head_race import _JOINED

    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    provenance = _JOINED[repo] if _join(repo).ok else None
    assert provenance is not None and not provenance.error
    source_oid = _run(repo, "rev-parse", "item")
    assert provenance.candidate[:2] == (provenance.candidate[0], source_oid)
    assert provenance.candidate[0] and provenance.candidate[2] is not None
    assert G.run(repo, "merge", "--quit").ok
    assert G.run(repo, "reset", "--merge").ok
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    paths, problems = _put_back(repo, "item", start)

    assert paths == [] and problems
    assert G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "item\n"


def test_squash_absent_marker_is_a_strategy_scoped_rid_not_stale_or_foreign(tmp_path):
    repo = _repo(tmp_path)
    token = MP._new_merge_attempt()
    args = MP._merge_attempt_args(
        ["merge", "--no-ff", "--no-commit", "-m", "joined squash", "item"], token
    )
    assert G.run(repo, *args).ok
    staging = MP._observe_merge_attempt(repo, token, "item")
    assert MP._drop_own_merge_head(repo, staging, terminal=False) == []

    provenance = MP._observe_merge_attempt(repo, token, "item", squash=True)

    assert not provenance.error
    assert provenance.candidate[0] == token
    assert provenance.candidate[1] == "<squash-no-merge-head>"
    assert provenance.candidate[2] is None
    assert MP._merge_head_is_current(repo, provenance)
    assert not MP._merge_head_is_current(repo, provenance, "item", squash=False)
    assert not MP._merge_head_is_current(repo, provenance, "item", squash=None)


def test_squash_marker_location_failure_is_reported_not_raised(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    token = MP._new_merge_attempt()
    args = MP._merge_attempt_args(
        ["merge", "--no-ff", "--no-commit", "-m", "joined squash", "item"], token
    )
    assert G.run(repo, *args).ok
    staging = MP._observe_merge_attempt(repo, token, "item")
    assert MP._drop_own_merge_head(repo, staging, terminal=False) == []
    provenance = MP._observe_merge_attempt(repo, token, "item", squash=True)
    real_git_path = MP._git_path

    def missing_marker_path(tree, name):
        return None if name == "MERGE_HEAD" else real_git_path(tree, name)

    monkeypatch.setattr(MP, "_git_path", missing_marker_path)

    problems = MP._drop_own_merge_head(repo, provenance)

    assert problems and "could not locate" in problems[0]


def test_ordinary_joined_put_back_still_completes(tmp_path):
    """A single truthful no-ff lineage restores paths and removes only its marker."""
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok

    paths, problems = _put_back(repo, "item", start)

    assert problems == [] and set(paths) == {"code.py", "new.py"}
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "new.py").exists()


def test_terminal_putback_also_clears_squash_message(tmp_path):
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    assert _join(repo).ok
    squash_message = repo / ".git" / "SQUASH_MSG"
    squash_message.write_text("stale squash state\n")

    paths, problems = _put_back(repo, "item", start)

    assert problems == [] and set(paths) == {"code.py", "new.py"}
    assert not squash_message.exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / ".git" / "MERGE_MSG").exists()


def test_ff_only_rechecks_actual_merge_tip_before_advancing_head(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _run(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("non ff history\n")
    _run(repo, "add", "other.txt")
    _run(repo, "commit", "-qm", "non ff history")
    non_ff = _run(repo, "rev-parse", "HEAD")
    _run(repo, "checkout", "-q", "main")
    (repo / "main-history.txt").write_text("divergent target\n")
    _run(repo, "add", "main-history.txt")
    _run(repo, "commit", "-qm", "divergent target")
    _run(repo, "checkout", "-q", "-B", "item", "main")
    (repo / "item-history.txt").write_text("initial ff source\n")
    _run(repo, "add", "item-history.txt")
    _run(repo, "commit", "-qm", "initial ff source")
    _run(repo, "checkout", "-q", "main")
    start = _run(repo, "rev-parse", "HEAD")
    cfg = Config()
    cfg.worktree.merge_strategy = "ff-only"
    real = W.git

    def amend_source_after_precheck(where, *args, **kwargs):
        if args[:1] == ("merge",):
            assert G.run(repo, "update-ref", "refs/heads/item", non_ff).ok
        return real(where, *args, **kwargs)

    monkeypatch.setattr(W, "git", amend_source_after_precheck)

    r = M._merge_here(repo, cfg, "item", "ff item")

    assert not r.ok
    assert _run(repo, "rev-parse", "HEAD") == start
    assert _run(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "other.txt").exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / ".git" / "MERGE_MSG").exists()


def test_ff_publication_and_retention_use_one_immutable_source_tip(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    target_before = _run(repo, "rev-parse", "item")
    tree = _run(repo, "rev-parse", "item^{tree}")
    later = _run(repo, "commit-tree", tree, "-p", target_before, "-m", "later item tip")
    cfg = Config()
    cfg.worktree.merge_strategy = "ff-only"
    real = W.git
    published = []

    def advance_source_between_stage_and_publish(where, *args, **kwargs):
        result = real(where, *args, **kwargs)
        if args[:1] == ("rev-parse",) and args[-1] == "item^{commit}":
            result = G.GitResult(0, later, "")
        if args[:2] == ("update-ref", "HEAD"):
            published.append((args, kwargs))
        return result

    monkeypatch.setattr(W, "git", advance_source_between_stage_and_publish)

    r = M._merge_here(repo, cfg, "item", "ff item")

    assert r.ok, r.err
    assert published
    assert published[0][1]["env"][M.SQUASH_OF] == target_before
    assert _run(repo, "rev-parse", "HEAD") == target_before
    assert _run(repo, "rev-parse", "refs/heads/item") == target_before
    assert _run(repo, "status", "--porcelain") == ""


def test_ff_only_lost_ref_update_restores_head_index_and_worktree(tmp_path):
    repo = _repo(tmp_path)
    start = _run(repo, "rev-parse", "HEAD")
    lock = repo / ".git" / "refs" / "heads" / "main.lock"
    lock.write_bytes(b"")

    cfg = Config()
    cfg.worktree.merge_strategy = "ff-only"
    try:
        r = M._merge_here(repo, cfg, "item", "ff item")
    finally:
        lock.unlink(missing_ok=True)

    assert not r.ok
    assert _run(repo, "rev-parse", "HEAD") == start
    assert _run(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "code.py").read_text() == "base\n"
    assert not (repo / "new.py").exists()
    assert not (repo / ".git" / "MERGE_HEAD").exists()
    assert not (repo / ".git" / "MERGE_MSG").exists()


def test_an_own_conflicted_merge_is_put_back_and_closed(tmp_path):
    repo = _repo(tmp_path)
    (repo / "code.py").write_text("main\n")
    _run(repo, "commit", "-qam", "main edit")

    r = M._merge_here(repo, Config(), "item", "merge item")

    assert not r.ok and "is as it was" in r.err
    assert not G.run(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok
    assert not (repo / ".git" / "MERGE_MSG").exists()
    assert _run(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "code.py").read_text() == "main\n"
    assert not (repo / "new.py").exists()


def test_an_already_open_merge_is_neither_restarted_nor_aborted(tmp_path):
    repo = _repo(tmp_path)
    assert G.run(repo, "merge", "--no-ff", "--no-commit", "item").ok

    r = M._merge_here(repo, Config(), "item", "another merge")

    assert not r.ok
    assert _run(repo, "rev-parse", "MERGE_HEAD") == _run(repo, "rev-parse", "item")
    assert (repo / "code.py").read_text() == "item\n"


def test_provenance_suffix_preserves_caller_comment_lines_in_commit_message(tmp_path):
    repo = _repo(tmp_path)
    message = "merge item\n\n# keep me\n\nbody"

    r = M._merge_here(repo, Config(), "item", message)

    assert r.ok, r.err
    assert _run(repo, "log", "-1", "--pretty=%B") == message
    assert "ddflow-merge-attempt" not in _run(repo, "log", "-1", "--pretty=%B")
