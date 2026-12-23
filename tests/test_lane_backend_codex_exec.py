"""FL-codex-exec-backend: the `codex-exec` lane backend, and a routeless harness-login spawn.

Nothing real runs: the only codex is a fake script on PATH.
"""

# ruff: noqa: F811  (pytest fixtures imported from a sibling test)
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _wait import scaled, wait_until
from test_spawn_run import (  # noqa: F401  (fixtures)
    _clean_env,
    _stop_all,
    approve,
    proj,
)

from ddflow.services.lanes import backend as B
from ddflow.services.lanes import registry as REG

FAKE = """#!{py}
import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.172.0"); sys.exit(0)
sys.stdin.read()
for e in ({{"type": "thread.started", "thread_id": "t-1"}},
          {{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}):
    print(json.dumps(e), flush=True)
"""
CX = (
    '\n[template.cx]\nharness = "codex"\nfamily = "openai"\nauth = "harness_login"\n'
    "full_access = true\nbudget_usd = 1.0\nprice_in = 0.0\nprice_out = 0.0\n"
    "trust = 1\n"
)


@pytest.fixture
def cx(proj, tmp_path):
    p = tmp_path / "bin" / "codex"  # `proj` put this directory first on PATH
    p.write_text(FAKE.format(py=sys.executable))
    p.chmod(0o755)
    f = proj / ".ddflow" / "local" / "lane-templates.toml"
    f.write_text(f.read_text() + CX)
    approve(proj, "cx")
    return proj


def test_the_codex_exec_backend_is_registered_and_cannot_steer(repo):
    assert "codex-exec" in B.backends()
    be = B.backend_for("codex-exec")
    assert be.verbs == {"start", "report", "stop", "status"}
    out = B.call("codex-exec", "steer", repo, lane="x", text="hi")
    assert out.exit == 2 and out.data["unavailable"]


def test_it_refuses_a_template_of_another_harness_and_claims_nothing(cx):
    out = B.call("codex-exec", "start", cx, template="cl", item="X-1")
    assert out.exit == 3 and "codex" in out.reason
    assert REG.entries(cx) == []


def test_a_routeless_login_template_is_not_refused_for_its_route(cx):
    """B-spawn-login-template-no-route: the spawn starts; the login consent is judged by the
    lane's own prepare."""
    out = B.call("codex-exec", "start", cx, template="cx", item="X-1")
    assert "the route cannot be read" not in (out.reason or "")
    assert out.exit == 0, out.reason
    lane = out.data["lane"]["id"]

    def state() -> str:
        return B.call("codex-exec", "status", cx, lane=lane).data["lane"]["state"]

    wait_until(lambda: state() not in ("starting", "running"), scaled(30))


def test_a_lane_that_is_not_a_codex_lane_is_refused(cx):
    started = B.call("spawn", "start", cx, template="cl", item="X-1")
    assert started.exit == 0, started.reason
    for verb in ("status", "report", "stop"):
        out = B.call("codex-exec", verb, cx, lane=started.data["lane"]["id"])
        assert out.exit == 3 and "not a codex" in out.reason, verb
