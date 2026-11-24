"""HR-probes-model: the one small batch of real model calls has a safety contract, tested with no docker
and no key: at most ten prompts, the key reaches the container only as an environment variable NAME
(`docker exec -e NAME`, never a value in any argv), a saved fixture never carries the value, and a 429
is retried with backoff inside a bounded budget, then stopped (never another key or provider)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "probes" / "hermes"))
import model_probes as MP
import run_model_probes as RUN
import runner as R

SECRET = "placeholder-value-for-the-test"  # a placeholder, not a credential


def res(rc=0, out="", err="") -> R.ExecResult:
    return R.ExecResult(["x"], rc, out, err, 0.1)


def test_the_default_route_is_the_consented_lan_endpoint_and_carries_no_key():
    flags = MP.PROVIDER_FLAGS
    # the shape is pinned by literals (the URL is the one thing taken from the environment)
    assert flags.startswith("--provider custom --base-url ")
    assert flags.endswith(" -m deepseek-ai/DeepSeek-V4.1-Flash-1017 --reasoning high")
    assert flags.count("--base-url") == 1 and MP.LAN_URL in flags
    assert flags.split("--base-url ")[1].split(" ")[0] == MP.LAN_URL
    assert "api-key" not in flags and MP.KEY_ENV == ""  # no key at all


def test_the_batch_is_at_most_ten_prompts_and_uses_only_the_named_key():
    assert 0 < len(MP.PROBES) <= 10
    for p in MP.PROBES:
        assert (
            "GEMINI_API_KEY" not in p.cmd and "--api-key" not in p.cmd
        )  # never inline, never a flag
        # ONE route: flags for `chat`, config for `-z` (its top level takes none of them); never another
        routed = MP.PROVIDER_FLAGS in p.cmd or ("provider: custom" in p.cmd and MP.LAN_URL in p.cmd)
        assert routed and "gemini" not in p.cmd, p.id


def test_every_prompt_is_bounded_by_a_turn_cap_and_a_timeout():
    for p in MP.PROBES:
        # `-z` has no --max-turns flag (its top-level parser rejects it): its cap is agent.max_turns
        capped = "--max-turns" in p.cmd or "max_turns:" in p.cmd
        assert capped and 0 < p.timeout <= MP.WALL_S, p.id


def test_every_working_directory_exists_before_it_is_used():
    """`--in DIR` and `cd DIR` need DIR: each is made in the same command (a missing one would
    read as 'the flag does not work')."""
    for p in MP.PROBES:
        for d in set(re.findall(r"(?:--in|cd) (/probe/\w+)", p.cmd)):
            assert f"mkdir -p {d}" in p.cmd, (p.id, d)


def test_the_key_goes_by_name_into_docker_exec_and_never_as_a_value():
    argv = R.exec_argv("c1", ["bash", "-lc", "hermes --version"], env_names=("GEMINI_API_KEY",))
    assert argv[:5] == ["docker", "exec", "-i", "-e", "GEMINI_API_KEY"]
    assert "=" not in argv[4]  # a bare NAME: docker reads the value from the caller's environment


def test_a_name_with_a_value_is_refused_so_no_secret_can_ride_in_an_argv():
    import pytest

    for bad in ("KEY=" + SECRET, "A B", "", "-x", "KEY;ls"):
        with pytest.raises(R.Refused) as err:
            R.exec_argv("c1", ["true"], env_names=(bad,))
        assert SECRET not in str(err.value)  # the refusal never echoes the offending text


def test_no_env_names_means_no_e_flag():
    assert "-e" not in R.exec_argv("c1", ["true"])


def test_a_429_is_retried_with_backoff_then_succeeds():
    seq = [res(1, err="Gemini HTTP 429"), res(1, out="RESOURCE_EXHAUSTED"), res(0, out="ok")]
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
    ex = R.FakeExec([res(1, err="HTTP 429")] * 50)
    out = R.backoff_run(
        ex, ["hermes"], timeout=30, budget_s=600,
        sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0],
    )  # fmt: skip
    assert out.rc == 1 and "429" in out.stderr
    assert now[0] <= 600 + 1 and len(ex.calls) < 50  # it stopped when the budget ran out


def test_a_bare_429_in_a_model_answer_or_a_duration_is_not_a_rate_limit():
    assert not R.rate_limited(res(1, out="the answer is 429", err="failed after 14295ms"))
    assert R.rate_limited(res(1, err="Gemini HTTP 429 (too_many_requests)"))
    assert R.rate_limited(res(1, err="HTTP/1.1 429 Too Many Requests"))  # a gateway's status line
    assert not R.rate_limited(res(0, out="HTTP 429"))  # a run that succeeded is not rate limited
    assert not R.rate_limited(res(124, out="a model said: Too Many Requests, Rate limit exceeded"))


def test_the_batch_stops_at_the_first_rate_limit_and_tries_nothing_else(tmp_path):
    ex = R.FakeExec([res(1, err="Gemini HTTP 429 (too_many_requests)")] * 20)
    code = RUN.run(ex, tmp_path, "0.23.3", "2026-11-24", (SECRET,), budget_s=0.0)
    assert code == 1
    probe_calls = [
        c for c in ex.calls if any(p.id in " ".join(c) or p.cmd == c[-1] for p in MP.PROBES)
    ]
    assert len(probe_calls) == 1  # the second prompt was never sent
    assert [f.name for f in tmp_path.glob("*.json")] == [MP.PROBES[0].id + ".json"]


def test_a_429_hidden_by_hermes_own_retry_still_stops_the_batch(tmp_path):
    """Hermes retries a 429 inside (10 minutes a time): the run just times out. Its log shows it."""
    script = [res(124, err="timeout after 240s"), res(0, out="HTTP 429")]
    ex = R.FakeExec(script)
    assert RUN.run(ex, tmp_path, "0.23.3", "2026-11-24", (SECRET,), budget_s=0.0) == 1
    assert len(ex.calls) == 2  # the probe, then the log check; no third call


def test_a_clean_batch_runs_every_prompt(tmp_path):
    ex = R.FakeExec([res(0, out="ok"), res(0, out="")] * len(MP.PROBES))
    assert RUN.run(ex, tmp_path, "0.23.3", "2026-11-24", (SECRET,)) == 0
    assert len(list(tmp_path.glob("*.json"))) == len(MP.PROBES)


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


def test_the_batch_budget_stops_the_run_when_it_is_spent(tmp_path):
    now = [0.0]
    ex = R.FakeExec([res(0, out="ok"), res(0, out="")] * len(MP.PROBES))
    clock = lambda: now[0]  # noqa: E731

    class Slow(R.FakeExec):
        def run(self, argv, *, timeout, stdin=None):
            now[0] += 700.0  # each prompt takes 700 s of the 2700 s budget
            return super().run(argv, timeout=timeout, stdin=stdin)

    slow = Slow([res(0, out="ok"), res(0, out="")] * 20)
    code = RUN.run(slow, tmp_path, "0.23.3", "2026-11-24", (), batch_budget_s=2700.0, clock=clock)
    assert code == 3  # budget spent, not rate limited
    assert 1 <= len(list(tmp_path.glob("*.json"))) < len(MP.PROBES)
    del ex
