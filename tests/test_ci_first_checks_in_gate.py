"""A first check that fails newly is named where a run may not register itself
(B-ci-first-checks-ask-base-refused).

To tell a new failure from the base's own, `ddflow ci run` runs the failing tests on the base. That run
announces itself in the project's in-flight registry. In a worktree of ddflow the branch's own copy may
not write there: ci ended with that refusal, and nobody learned which check had failed.
"""

import pytest
from test_ci_static_preflight import LONG, SIZE
from test_tree_guards import _branch, _ci, project  # noqa: F401  (project: a fixture)

from ddflow.adapters.unreviewed import UnreviewedWrite
from ddflow.config import Config
from ddflow.services import inflight as INF

KEY = "ab" * 32


def _refused_at(monkeypatch, name: str) -> None:
    """The in-flight registry cannot be written, at its folder or at a run's lock."""

    def refuse(*_a, **_k):
        raise UnreviewedWrite("this ddflow may not write to the real project")

    if name == "the lock":
        monkeypatch.setattr(INF.fsio, "file_lock", refuse)
    else:
        real = type(INF.registry_dir(INF.Path(__file__).parent)).mkdir

        def mkdir(self, *a, **k):
            return refuse() if self.name == INF.DIR[0] else real(self, *a, **k)

        monkeypatch.setattr(INF.Path, "mkdir", mkdir)


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


@pytest.mark.parametrize("at", ["the folder", "the lock"])
def test_a_run_that_cannot_register_runs_without_sharing(project, monkeypatch, at):  # noqa: F811
    _refused_at(monkeypatch, at)
    with INF.enter(project, KEY, Config.load(project)) as ticket:
        assert ticket.state == "off" and ticket.owner
        ticket.publish("passed", {})  # nobody waits, and it is no error


def test_ci_names_the_first_check_that_failed(project, monkeypatch):  # noqa: F811
    _branch(project, LONG)
    _refused_at(monkeypatch, "the lock")
    res = _ci(project, preflight=[SIZE])
    assert res.status == "failed" and "no other test ran" in res.reason, res
    assert SIZE in res.reason and any(SIZE in i for i in res.failures["failed_tests"])
