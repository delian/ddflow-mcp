"""FL-codex-exec: the headless `codex exec --json` lane, against a FAKE codex script.

No real codex runs and nothing is sent to a provider. The live smoke test at the end is skipped
unless DDFLOW_CODEX_LIVE=1 and uses a trivial prompt in an empty scratch directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.adapters import toml as TOML
from ddflow.services import streams
from ddflow.services.engines import stream_map as SM
from ddflow.services.lanes import codex_exec as CE

GOOD = [
    {"type": "thread.started", "thread_id": "t-1"},
    {"type": "turn.started"},
    {
        "type": "item.started",
        "item": {"id": "i1", "type": "command_execution", "status": "in_progress"},
    },
    {
        "type": "item.completed",
        "item": {"id": "i1", "type": "command_execution", "status": "completed"},
    },
    {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "done"}},
    {
        "type": "turn.completed",
        "usage": {"input_tokens": 11, "cached_input_tokens": 3, "output_tokens": 2},
    },
]

FAKE = """#!{py}
import json, sys
json.dump({{"argv": sys.argv[1:], "stdin_tty": sys.stdin.isatty(), "stdin": sys.stdin.read()}}, open({rec!r}, "w"))
for e in {events!r}:
    print(json.dumps(e), flush=True)
sys.exit({code})
"""


def fake(tmp_path, events=GOOD, code=0) -> str:
    p = tmp_path / "codex"
    p.write_text(
        FAKE.format(py=sys.executable, rec=str(tmp_path / "rec.json"), events=events, code=code)
    )
    p.chmod(0o755)
    return str(p)


def worktree(tmp_path) -> Path:
    main = tmp_path / "main"
    main.mkdir()
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(main),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "i",
        ],
        check=True,
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
    return wt


def test_parse_success_and_usage():
    r = CE.parse_stream(json.dumps(e) for e in GOOD)
    assert r.state == CE.COMPLETED and r.thread_id == "t-1" and r.final_message == "done"
    assert r.usage["input_tokens"] == 11 and r.skipped == 0


def test_missing_turn_completed_is_failure():
    r = CE.parse_stream(json.dumps(e) for e in GOOD[:-1])
    assert r.state == CE.MISSING and not r.ok and "turn.completed" in r.error


def test_turn_failed_and_garbage_lines():
    lines = ["not json", json.dumps({"type": "turn.failed", "error": {"message": "boom"}})]
    r = CE.parse_stream(lines, 1)
    assert r.state == CE.FAILED and r.error == "boom" and r.skipped == 1


def test_argv_shape_and_no_approval_flag(tmp_path):
    s = CE.ExecSettings(binary="/x/codex", model="m", config={"a.b": "1"}, ephemeral=True)
    a = CE.argv(s, cwd=tmp_path, resume="t-1", output_file="/o")
    assert a[:3] == ["/x/codex", "exec", "--json"] and "--ask-for-approval" not in a
    assert 'approval_policy="never"' in a and "a.b=1" in a and a[-2:] == ["resume", "t-1"]


@pytest.mark.parametrize("pol", ["untrusted", "bogus"])
def test_bad_policy_refused(tmp_path, pol):
    with pytest.raises(CE.ExecRefused):
        CE.argv(CE.ExecSettings(approval_policy=pol), cwd=tmp_path)


def test_full_access_needs_explicit_setting_and_worktree(tmp_path):
    wt = worktree(tmp_path)
    with pytest.raises(CE.ExecRefused, match="explicitly"):
        CE.argv(CE.ExecSettings(sandbox=CE.FULL_ACCESS), cwd=wt)
    s = CE.ExecSettings(sandbox=CE.FULL_ACCESS, allow_full_access=True)
    with pytest.raises(CE.ExecRefused, match="worktree"):
        CE.argv(s, cwd=tmp_path / "main")
    assert "danger-full-access" in CE.argv(s, cwd=wt)
    assert CE.record(s, wt)["full_access"] == {"explicit": True, "worktree": str(wt)}
    assert "full_access" not in CE.record(CE.ExecSettings(), wt)


def test_main_checkout_is_not_a_linked_worktree(tmp_path):
    worktree(tmp_path)
    assert not CE.is_linked_worktree(tmp_path / "main")


def test_forged_gitdir_pointer_is_not_a_worktree(tmp_path):
    d = tmp_path / "fake"
    d.mkdir()
    (d / ".git").write_text("gitdir: /tmp/worktrees/fake\n")
    assert not CE.is_linked_worktree(d)
    (tmp_path / "worktrees" / "fake").mkdir(parents=True)  # a reciprocal pair of forged files
    (tmp_path / "worktrees" / "fake" / "gitdir").write_text(str(d / ".git"))
    (d / ".git").write_text(f"gitdir: {tmp_path / 'worktrees' / 'fake'}\n")
    assert not CE.is_linked_worktree(d)
    assert not CE.is_linked_worktree(tmp_path / "main_missing")
    s = CE.ExecSettings(sandbox=CE.FULL_ACCESS, allow_full_access=True)
    with pytest.raises(CE.ExecRefused, match="worktree"):
        CE.argv(s, cwd=d)
    assert CE.is_linked_worktree(worktree(tmp_path))


def test_from_mapping_refuses_unknown():
    with pytest.raises(CE.ExecRefused):
        CE.from_mapping({"sandbox": "read-only", "yolo": True})
    assert CE.from_mapping({"model": "m"}).model == "m"


def test_run_with_fake_codex_closes_stdin(tmp_path):
    wt = worktree(tmp_path)
    s = CE.ExecSettings(binary=fake(tmp_path))
    res = CE.run(s, cwd=wt, prompt="hi")
    assert res.ok and res.final_message == "done" and res.thread_id == "t-1"
    rec = json.loads((tmp_path / "rec.json").read_text())
    assert rec["stdin"] == "" and rec["argv"][-1] == "hi"
    assert CE.outcome(res, "L").exit == 0


def test_run_nonzero_exit_and_missing_binary(tmp_path):
    res = CE.run(CE.ExecSettings(binary=fake(tmp_path, code=1)), cwd=tmp_path, prompt="x")
    assert not res.ok and res.state == CE.FAILED
    res = CE.run(CE.ExecSettings(binary=str(tmp_path / "nope")), cwd=tmp_path, prompt="x")
    assert res.state == CE.FAILED and "did not start" in res.error


def test_steer_is_unavailable():
    assert CE.STEER.startswith("unavailable")


def test_stream_rules_map_events():
    rules = SM.parse_rules(TOML.DEFAULT.read(streams.packaged_path("codex"))["rule"])
    evs = [e.event for line in GOOD for e in SM.map_line_all(json.dumps(line), rules)]
    assert evs == ["started", "tool", "progress", "usage", "settled"]


@pytest.mark.skipif(
    os.environ.get("DDFLOW_CODEX_LIVE") != "1", reason="live smoke: set DDFLOW_CODEX_LIVE=1"
)
def test_live_smoke(tmp_path):
    binary = os.environ.get("DDFLOW_CODEX_BIN", "")  # empty: a PATH lookup of the CLI
    s = CE.ExecSettings(
        binary=binary, sandbox="read-only", ephemeral=True, skip_git_repo_check=True, timeout_s=120
    )
    res = CE.run(s, cwd=tmp_path, prompt="Reply with the single word ok.")
    assert res.ok


def test_config_cannot_override_the_sandbox_or_approval(tmp_path):
    for key in ("sandbox_mode", "approval_policy", "permissions.x"):
        with pytest.raises(CE.ExecRefused, match="own field"):
            CE.argv(CE.ExecSettings(config={key: "x"}), cwd=tmp_path)


def test_a_non_dict_error_payload_does_not_crash():
    r = CE.parse_stream([json.dumps({"type": "error", "error": "boom"})])
    assert r.state == CE.FAILED and r.error == "boom"


def test_a_dash_prompt_is_sent_unchanged(tmp_path):
    res = CE.run(CE.ExecSettings(binary=fake(tmp_path)), cwd=tmp_path, prompt="-n\nhello")
    assert res.ok
    rec = json.loads((tmp_path / "rec.json").read_text())
    assert rec["argv"][-2:] == ["--", "-n\nhello"]


@pytest.mark.parametrize("key", ["approval_policy ", '"approval_policy"', "a..b", "", "x=y", "-c"])
def test_non_canonical_config_keys_are_refused(tmp_path, key):
    with pytest.raises(CE.ExecRefused):
        CE.argv(CE.ExecSettings(config={key: "x"}), cwd=tmp_path)


def test_a_deeply_nested_line_is_skipped_not_raised():
    r = CE.parse_stream(["[" * 100000 + "]" * 100000, json.dumps(GOOD[0])])
    assert r.skipped == 1 and r.thread_id == "t-1" and not r.ok


def test_stderr_is_kept_when_the_cli_dies_before_any_event(tmp_path):
    p = tmp_path / "codex"
    p.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('auth refused here')\nsys.exit(1)\n"
    )
    p.chmod(0o755)
    res = CE.run(CE.ExecSettings(binary=str(p)), cwd=tmp_path, prompt="x")
    assert not res.ok and "auth refused here" in res.error


@pytest.mark.parametrize(
    "raw",
    [
        {"allow_full_access": "false"},
        {"allow_full_access": 1},
        {"ephemeral": "false"},
        {"model": 3},
    ],
)
def test_wrong_typed_settings_are_refused(raw):
    with pytest.raises(CE.ExecRefused, match="wrong type"):
        CE.from_mapping(raw)
    assert CE.from_mapping({"allow_full_access": True, "timeout_s": 5}).allow_full_access is True


def test_config_members_must_be_text():
    for bad in ({1: "x"}, {"a.b": True}):
        with pytest.raises(CE.ExecRefused, match="text"):
            CE.from_mapping({"config": bad})


def test_a_relative_cwd_is_one_path_for_check_and_child(tmp_path, monkeypatch):
    (tmp_path / "wt").mkdir()
    monkeypatch.chdir(tmp_path)
    a = CE.argv(CE.ExecSettings(binary="/x/codex"), cwd=Path("wt"))
    assert a[a.index("-C") + 1] == str((tmp_path / "wt").resolve())


def test_run_gives_the_child_the_resolved_cwd(tmp_path, monkeypatch):
    (tmp_path / "wt").mkdir()
    monkeypatch.chdir(tmp_path)
    seen = {}

    def cap(cmd, **kw):
        seen["cwd"], seen["cmd"] = kw["cwd"], cmd
        return type(
            "C", (), {"ran": True, "returncode": 0, "stdout": "", "stderr": "", "timed_out": False}
        )()

    CE.run(CE.ExecSettings(binary="/x/codex"), cwd=Path("wt"), prompt="p", capture=cap)
    want = str((tmp_path / "wt").resolve())
    assert seen["cwd"] == want and seen["cmd"][seen["cmd"].index("-C") + 1] == want
