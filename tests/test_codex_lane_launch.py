"""FL-codex-exec-backend: a supervised Codex lane can be launched from an approved template.

The lane logs in with the operator's consented, read-only login files, may run with Codex's own
sandbox off ONLY inside a linked git worktree, and only when its template says so. Only the FAKE
codex of tests/test_descriptor_codex_headless.py runs: no real agent, no login, no network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log
from test_descriptor_codex_headless import fake_codex
from test_lane_launch_generic import _env, request, tpl, tree  # noqa: F401  (fixtures)

from ddflow.core.model import fold
from ddflow.services.lanes import auth as AU
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import prepare as PR

FULL = "danger-full-access"
LOGIN = "FAKE-CODEX-LOGIN"
FILES = ["~/.codex/auth.json"]


@pytest.fixture
def real_home(tmp_path, monkeypatch):
    home = tmp_path / "real-home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text(LOGIN)
    monkeypatch.setenv("HOME", str(home))
    return home


def cx(**kw) -> T.Template:
    base = {"name": "cx", "harness": "codex", "route": "", "family": "openai",
            "auth": AU.HARNESS_LOGIN, "full_access": True, "price_in": 0.0, "price_out": 0.0}  # fmt: skip
    return tpl(**{**base, **kw})


def consented(t: T.Template):
    """The folded state: the template approved and the codex login pass-through consented."""
    log = Log()
    log.task("X-1", "src/a/*.py")
    log.add("approval.granted", t.subject, "op", T0, digest=t.digest(), human=True,
            user="op", host="h", token_hash="", note="")  # fmt: skip
    log.add("approval.granted", AU.subject("codex"), "op", T0, digest=AU.digest("codex", FILES),
            human=True, user="op", host="h", token_hash="", note="")  # fmt: skip
    return fold(list(log.events), strict=False)


def launch(tmp_path, tree, t=None, **kw):
    t = t or cx()
    args = {"t": t, "binary": fake_codex(tmp_path), "state": consented(t), **kw}
    req = request(tmp_path, tree, **args)
    req.cfg.lanes.auth = {"codex": FILES}
    return LN.launch(req)


def seen(tmp_path, r) -> dict:
    list(r.driver.events(r.handle, idle_s=10))
    return json.loads((tmp_path / "crecord.json").read_text())


def stop(r, repo, home) -> None:
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("codex", repo).cleanup(home)


def test_full_access_is_off_by_default_and_in_the_approved_digest():
    off, on = cx(full_access=False), cx()
    assert "full_access" not in off.body() and T.Template("a", "codex", "r", "f").full_access is False
    assert "full_access = true" in on.body() and on.digest() != off.digest()


def test_full_access_is_refused_for_a_harness_that_cannot_do_it(tree):
    repo, _wt, _home = tree
    bad = T.problems(tpl(harness="claude", full_access=True), root=repo)
    assert any("full_access is not supported" in b for b in bad), bad


def test_without_full_access_the_lane_keeps_the_workspace_sandbox(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree, cx(full_access=False))
    assert isinstance(r, LN.Launched), r
    a = seen(tmp_path, r)["argv"]
    assert a[a.index("--sandbox") + 1] == "workspace-write"
    assert "sandbox is OFF" not in r.decision_note
    stop(r, repo, home)


def test_a_full_access_lane_runs_in_its_worktree_and_says_so(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    got = seen(tmp_path, r)
    a = got["argv"]
    assert a[a.index("--sandbox") + 1] == FULL
    assert 'approval_policy="never"' in a
    assert "sandbox is OFF" in r.decision_note
    stop(r, repo, home)


def test_full_access_outside_a_linked_worktree_starts_nothing(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, (repo, repo, home))  # the primary checkout is no linked worktree
    assert isinstance(r, LN.Refused), r
    assert "worktree" in " ".join(r.reasons)
    assert not (tmp_path / "crecord.json").exists()


def test_the_login_copy_is_where_the_redirected_codex_home_reads_it(tmp_path, tree, real_home):
    repo, _wt, home = tree
    r = launch(tmp_path, tree)
    assert isinstance(r, LN.Launched), r
    got = seen(tmp_path, r)
    copy = Path(got["codex_home"]) / "auth.json"
    assert copy.read_text() == LOGIN and (copy.stat().st_mode & 0o777) == 0o400
    stop(r, repo, home)
    assert not copy.exists()
    assert (real_home / ".codex" / "auth.json").read_text() == LOGIN
