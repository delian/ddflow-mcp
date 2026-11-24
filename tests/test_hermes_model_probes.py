"""HR-probes-model: the one small batch of real model calls has a safety contract, tested with no docker
and no key: at most ten prompts, the key reaches the container only as an environment variable NAME
(`docker exec -e NAME`, never a value in any argv), a saved fixture never carries the value, and a 429
is retried with backoff inside a bounded budget, then stopped (never another key or provider)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "probes" / "hermes"))
import model_probes as MP
import runner as R

SECRET = "placeholder-value-for-the-test"  # a placeholder, not a credential


def res(rc=0, out="", err="") -> R.ExecResult:
    return R.ExecResult(["x"], rc, out, err, 0.1)


def test_the_batch_is_at_most_ten_prompts_and_uses_only_the_named_key():
    assert 0 < len(MP.PROBES) <= 10
    for p in MP.PROBES:
        assert MP.KEY_ENV == "GEMINI_API_KEY"
        assert (
            "GEMINI_API_KEY" not in p.cmd and "--api-key" not in p.cmd
        )  # never inline, never a flag
        assert "--provider gemini" in p.cmd  # the one provider: no other is tried


def test_every_prompt_is_bounded_by_a_turn_cap_and_a_timeout():
    for p in MP.PROBES:
        assert "--max-turns" in p.cmd and 0 < p.timeout <= 300, p.id


def test_the_key_goes_by_name_into_docker_exec_and_never_as_a_value():
    argv = R.exec_argv("c1", ["bash", "-lc", "hermes --version"], env_names=("GEMINI_API_KEY",))
    assert argv[:5] == ["docker", "exec", "-i", "-e", "GEMINI_API_KEY"]
    assert "=" not in argv[4]  # a bare NAME: docker reads the value from the caller's environment


def test_no_env_names_means_no_e_flag():
    assert "-e" not in R.exec_argv("c1", ["true"])


def test_a_429_is_retried_with_backoff_then_succeeds():
    seq = [res(1, err="429 Too Many Requests"), res(1, out="RESOURCE_EXHAUSTED"), res(0, out="ok")]
    slept, now = [], [0.0]
    ex = R.FakeExec(seq)
    out = R.backoff_run(
        ex, ["hermes"], timeout=30, budget_s=1800,
        sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)), clock=lambda: now[0],
    )  # fmt: skip
    assert out.rc == 0 and len(ex.calls) == 3
    assert slept == sorted(slept) and slept[1] > slept[0]  # it backs off, it does not hammer


def test_the_retry_budget_is_bounded_and_the_last_429_is_returned():
    now = [0.0]
    ex = R.FakeExec([res(1, err="429")] * 50)
    out = R.backoff_run(
        ex, ["hermes"], timeout=30, budget_s=600,
        sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0],
    )  # fmt: skip
    assert out.rc == 1 and "429" in out.stderr
    assert now[0] <= 600 + 1 and len(ex.calls) < 50  # it stopped when the budget ran out


def test_a_non_rate_limit_failure_is_not_retried():
    ex = R.FakeExec([res(1, err="credentials or agent init failed")])
    R.backoff_run(
        ex, ["hermes"], timeout=30, budget_s=1800, sleep=lambda s: None, clock=lambda: 0.0
    )
    assert len(ex.calls) == 1


def test_a_saved_model_fixture_never_carries_the_key(tmp_path):
    r = res(0, out=f"leaked {SECRET} here", err=SECRET)
    path = R.save(tmp_path, "m1", r, version="0.23.3", date="2026-11-24", secrets=(SECRET,))
    text = path.read_text()
    assert SECRET not in text and "[redacted]" in text
    assert json.loads(text)["version"] == "0.23.3"
