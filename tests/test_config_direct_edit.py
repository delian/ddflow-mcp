"""A direct edit of the config files cannot quietly loosen a person-only setting (B710499fb50).

The config guard judges writes made through ddflow. An agent that wrote the file itself switched
on standing approval or emptied the forbidden list at once, with no trace. The pre-tool hook
refuses such an edit of the files in force, judged by its result; one that gets past it (an
interpreter, a merge) is named by doctor and the brief until a person settles it.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from _cli_helpers import run_cli
from test_pretool_refusal_holds import _denied, _hook

from ddflow.config import Config
from ddflow.services import configwrite as CW
from ddflow.services import forbidden as FB
from ddflow.services.swarm import lanehooks_check as CK


def _record():
    """The module under test, asked for late so the file still collects without it."""
    from ddflow.services.approvals import config_record

    return config_record


LOOSE = "[approvals]\nauto_approve_after_retries = 1\n"


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE", FB.ENV_ALLOW):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == 0
    (repo / ".ddflow" / "local").mkdir(exist_ok=True)
    return repo


def _config(repo, layer="file"):
    base = repo / ".ddflow" if layer == "file" else repo / ".ddflow" / "local"
    return base / "config.toml"


def _bash(repo, command, cwd=None):
    code, out, err = _hook(repo, cwd or repo, "Bash", {"command": command})
    why = _denied(out)
    assert code == 0 and (why or (out, err) == ("", "")), out + err  # allowed is DECIDED: silent
    return why


# -- the shell -------------------------------------------------------------------------------

WRITES = [
    "echo x > .ddflow/local/config.toml",
    "printf 'x' >> .ddflow/config.toml",
    "printf x >.ddflow/config.toml",
    "printf x 1>>.ddflow/local/config.toml",
    "cat > .ddflow/config.toml <<'E'\n[hooks]\nE",
    "echo x | tee -a .ddflow/local/config.toml",
    "sed -i s/a/b/ .ddflow/config.toml",
    "python -c 'x' 2> .ddflow/config.toml",
    "python -c 'x' 1>>.ddflow/config.toml",
    "cp /tmp/x .ddflow/config.toml",
    "cd .ddflow && echo x >> config.toml",
    "X=1 env tee .ddflow/gates.toml",
    "rm .ddflow/local/config.toml",
    "echo '{}' > .ddflow/local/config-record.json",
    "cp /tmp/config.toml .ddflow/",
    "mv .ddflow/config.toml /tmp/x",
    "cp -t .ddflow /tmp/config.toml",
    "rsync -at /tmp/x .ddflow/config.toml",
    "rsync -a /tmp/prepared/ .ddflow/",
    "cp -r /tmp/prepared/. .",
    "cp -ft .ddflow/local /tmp/a /tmp/config.toml",
    "install --target-directory .ddflow /tmp/config.toml",
    "mv --target-directory=.ddflow /tmp/config.toml",
    # a directory that holds one of them, replaced or removed whole
    "cp -a /tmp/local .ddflow/",
    "cp -a /tmp/local/ .ddflow",
    "cp -r /tmp/.ddflow .",
    "cp -rT /tmp/prepared .ddflow/local",
    "cp -Tr /tmp/prepared .ddflow/local",
    "cp -aTv /tmp/prepared .ddflow",
    "cp -r -T /tmp/prepared .ddflow/local",
    "cp -TrS.bak /tmp/prepared .ddflow/local",
    "cp -r --no-target-directory /tmp/prepared .ddflow/local",
    "cp -r --no-target /tmp/prepared .ddflow/local",
    "cp -r /tmp/prepared .ddflow/local -T",
    "rsync -a /tmp/local .ddflow",
    "rm -r .ddflow/local",
    "rm -r .ddflow/local/",
    "rm -r .ddflow/loc*",
    "rm -r .ddflow/local/*",
    "cd .ddflow/local && rm -r ../local",
]
READS = [
    "cat .ddflow/config.toml",
    "cp .ddflow/config.toml /tmp/x",
    "sed -n 1,5p .ddflow/config.toml > /tmp/out",
    "grep x .ddflow/config.toml 2> /dev/null",
    "echo '> .ddflow/config.toml'",
    "echo x > config.toml",
    "cp notes.md .ddflow/local/",
    "cp -t /tmp .ddflow/config.toml",
    "cp -r out .ddflow/local/",
    "cp -r /tmp/pkg/ .",
    "rsync -a src/ dst/",
    "rsync -a /tmp/pkg/sub .",
    "rm -r build/ .ddflow/worktrees/x",
    "echo x > .ddflow/local/notes.log 2>&1",
    "ddflow config lease.ttl_s 60",
    "rm -r .ddflow/local/tmp",
    "rm .ddflow/local/*.log",
    "rm *.toml",
    "cp -a /tmp/local /tmp/other/",
    "cp -Tr /tmp/prepared build",
    "cp -rSOLDT out .ddflow/local",
    "cp -r --no-clobber out .ddflow/local",
    "cp -a .ddflow/local /tmp/copy",
]


@pytest.mark.parametrize("command", WRITES)
def test_a_shell_write_of_a_config_file_in_force_is_refused(proj, command):
    why = _bash(proj, command)
    assert "ddflow config KEY VALUE" in why, (command, why)


@pytest.mark.parametrize("command", READS)
def test_a_read_or_another_file_is_not(proj, command):
    assert _bash(proj, command) == ""


@pytest.mark.parametrize("link", ["symlink_to", "hardlink_to"])
def test_another_name_of_the_same_file_is_the_same_file(proj, tmp_path, link):
    alias = tmp_path / "alias.toml"
    getattr(alias, link)(_config(proj))
    assert "ddflow config KEY VALUE" in _bash(proj, f"echo x | tee {alias}")
    args = {"file_path": str(alias), "content": LOOSE}
    _code, out, _err = _hook(proj, proj, "Write", args)
    assert "approvals.auto_approve_after_retries" in _denied(out), out


def test_another_projects_config_and_a_lanes_own_copy_are_free(proj, tmp_path):
    other = tmp_path / "scratch"
    (other / ".ddflow").mkdir(parents=True)
    assert _bash(proj, "echo x > .ddflow/config.toml", cwd=other) == ""
    assert run_cli(proj, "task", "add", "L-1", "--title", "a", "--globs", "a/*")[0] == 0
    assert run_cli(proj, "claim", "L-1", agent="lane-a")[0] == 0
    lane = proj / ".ddflow" / "worktrees" / "L-1"
    assert _bash(proj, "echo x >> .ddflow/config.toml", cwd=lane) == ""


def test_a_link_to_the_project_may_be_removed(proj, tmp_path):
    (tmp_path / "link").symlink_to(proj)
    assert _bash(proj, f"rm {tmp_path / 'link'}") == ""


# -- the edit tools: judged by the result ----------------------------------------------------


def _write(repo, layer, text):
    args = {"file_path": str(_config(repo, layer)), "content": text}
    _code, out, _err = _hook(repo, repo, "Write", args)
    return _denied(out)


@pytest.mark.parametrize("layer", ["file", "local"])
def test_a_write_that_loosens_a_person_only_setting_is_refused(proj, layer):
    before = _config(proj, layer).read_text() if _config(proj, layer).exists() else ""
    why = _write(proj, layer, before + "\n" + LOOSE)
    assert "approvals.auto_approve_after_retries" in why and "ddflow config" in why, why


def test_an_edit_is_judged_by_what_the_file_would_say(proj):
    path = _config(proj)
    path.write_text("[lease]\nttl_s = 77\n")
    edit = {"file_path": str(path), "old_string": "ttl_s = 77", "new_string": "ttl_s = 78"}
    _code, out, _err = _hook(proj, proj, "Edit", edit)
    assert "config guard" not in _denied(out), out
    edit["new_string"] = "ttl_s = 78\n" + LOOSE
    _code, out, _err = _hook(proj, proj, "Edit", edit)
    assert "approvals.auto_approve_after_retries" in _denied(out)


def test_an_edit_whose_result_cannot_be_told_is_refused(proj):
    args = {"file_path": str(_config(proj)), "patch": "?"}
    _code, out, _err = _hook(proj, proj, "Write", args)
    assert "ddflow config" in _denied(out)


def test_an_edit_of_a_file_that_is_not_text_is_refused(proj):
    _config(proj, "local").write_bytes(b"# \xff\n[lease]\nttl_s = 77\n")
    edit = {
        "file_path": str(_config(proj, "local")),
        "old_string": "ttl_s = 77",
        "new_string": "ttl_s = 77\n" + LOOSE,
    }
    _code, out, _err = _hook(proj, proj, "Edit", edit)
    assert "cannot be judged" in _denied(out), out


def test_the_lane_door_refuses_it_too(proj, monkeypatch, capsys):
    from types import SimpleNamespace

    for payload in (
        {"tool_name": "bash", "tool_input": {"command": WRITES[0]}},
        {"tool_name": "write", "tool_input": {"filePath": str(_config(proj)), "content": LOOSE}},
    ):
        text = json.dumps({**payload, "cwd": str(proj)})
        monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda text=text: text))
        assert CK.main(["--repo", str(proj), "--agent", "lane-x"]) == CK.REFUSE
        assert "ddflow config" in capsys.readouterr().err


# -- what got past the hook is named ---------------------------------------------------------


def _doctor(repo):
    return run_cli(repo, "doctor")[1]


def test_doctor_and_the_brief_name_a_setting_changed_by_hand(proj):
    assert "outside ddflow" not in _doctor(proj)
    _config(proj, "local").write_text(
        LOOSE + "[hooks]\nforbidden_commands = []\n[ci]\ntimeout_s = 9\n"
    )
    for text in (_doctor(proj), run_cli(proj, "brief")[1]):
        assert "outside ddflow" in text, text[:800]
        assert "approvals.auto_approve_after_retries" in text and "hooks.forbidden_commands" in text
        assert "ci.timeout_s" not in text
    now = Config.load(proj, env={})  # reported, and left to apply (Qcd96824c0a)
    assert now.approvals.auto_approve_after_retries == 1 and not now.hooks.forbidden_commands


def test_the_session_start_says_what_changed_and_how_to_confirm_or_undo_it(proj):
    _config(proj, "local").write_text('[locks]\nmode = "enforce"\n[approvals]\npolicy = []\n')
    _doctor(proj)
    _config(proj, "local").write_text('[approvals]\npolicy = ["claim_unavailable"]\n')
    args = ("hooks", "run", "session_start", "--harness", "claude", "--dry-run")
    lines = [ln for ln in run_cli(proj, *args)[1].splitlines() if "outside ddflow" in ln]
    assert len(lines) == 1, lines
    assert 'approvals.policy was [], is ["claim_unavailable"]' in lines[0], lines[0]
    assert "confirm" in lines[0] and "undo" in lines[0] and "ddflow config KEY VALUE" in lines[0]


def test_a_tightening_and_a_free_setting_are_not_named(proj):
    _doctor(proj)
    _config(proj, "local").write_text(
        '[enforce]\ncommit_without_lease = "block"\n[lease]\nttl_s = 60\n'
    )
    assert "outside ddflow" not in _doctor(proj)


def test_a_change_that_comes_with_a_merge_is_named(proj):
    _doctor(proj)
    path = _config(proj)
    path.write_text(path.read_text() + "\n" + LOOSE)
    for words in (["add", ".ddflow/config.toml"], ["commit", "-qm", "merged"]):
        subprocess.run(["git", "-C", str(proj), *words], check=True)
    assert "approvals.auto_approve_after_retries" in _doctor(proj)


def test_a_write_through_ddflow_is_recorded_as_settled(proj):
    _doctor(proj)
    key, value = "approvals.auto_approve_after_retries", "1"
    assert run_cli(proj, "config", key, value, "--local")[0] == 0  # a person's own shell
    assert Config.load(proj, env={}).approvals.auto_approve_after_retries == 1
    assert "outside ddflow" not in _doctor(proj)


def test_a_person_settles_a_change_by_hand_and_an_agent_cannot(proj):
    _doctor(proj)
    _config(proj, "local").write_text(LOOSE)
    key, value = "approvals.auto_approve_after_retries", "1"
    run_cli(proj, "config", key, value, "--local", agent="lane-a")  # the same value: no change
    assert key in _doctor(proj)
    assert run_cli(proj, "config", key, value, "--local")[0] == 0  # the same, by a person
    assert "outside ddflow" not in _doctor(proj)


def test_a_person_settles_what_no_tool_writes_by_deleting_the_record(proj):
    _doctor(proj)
    _config(proj, "local").write_text("[approvals]\naccept_chat_for_t3 = true\n")
    assert "approvals.accept_chat_for_t3" in _doctor(proj)
    assert "ddflow config KEY VALUE" in _bash(proj, "rm .ddflow/local/config-record.json")
    _record().path_of(proj).unlink()
    assert "outside ddflow" not in _doctor(proj)


def test_an_approval_given_in_a_worktree_settles_its_landing_once(proj):
    _doctor(proj)
    tree = proj.parent / "lane"
    subprocess.run(["git", "-C", str(proj), "add", ".ddflow/config.toml"], check=True)
    subprocess.run(["git", "-C", str(proj), "commit", "-qm", "config"], check=True)
    subprocess.run(["git", "-C", str(proj), "worktree", "add", "-q", str(tree)], check=True)
    key = "approvals.auto_approve_after_retries"
    done = CW.apply_edit(proj, CW.SetPairs([(key, 1)]), tree=tree, agent="lane-a", approved=True)
    assert not done.error, done.error
    _config(proj).write_text(_config(tree).read_text())  # it lands
    assert _record().drift(proj) == []
    back = CW.apply_edit(proj, CW.SetPairs([(key, 0)]), person=True)  # the operator takes it back
    assert not back.error and _record().drift(proj) == []
    _config(proj).write_text(_config(tree).read_text())  # by hand this time
    assert _record().drift(proj) == [key]


def test_a_record_written_meanwhile_is_not_overwritten(proj, monkeypatch):
    """`drift` compares first and takes the lock only to save: it must save what is there then."""
    record = _record()
    real = record.file_lock
    record.path_of(proj).unlink(missing_ok=True)

    def meanwhile(path, *a, **k):
        monkeypatch.setattr(record, "file_lock", real)
        done = CW.apply_edit(proj, CW.SetPairs([("merge.require_gates", "refuse")]), person=True)
        assert not done.error
        return real(path, *a, **k)

    monkeypatch.setattr(record, "file_lock", meanwhile)
    assert record.drift(proj) == [] and record.drift(proj) == []


def test_a_change_settled_meanwhile_is_not_named(proj, monkeypatch):
    """What was compared before the lock is compared again under it before it is reported."""
    record = _record()
    _doctor(proj)
    _config(proj, "local").write_text(LOOSE)
    real = record.file_lock

    def meanwhile(path, *a, **k):
        monkeypatch.setattr(record, "file_lock", real)
        pairs = CW.SetPairs([("approvals.auto_approve_after_retries", 1)])
        assert not CW.apply_edit(proj, pairs, layer="local", person=True).error
        return real(path, *a, **k)

    monkeypatch.setattr(record, "file_lock", meanwhile)
    assert record.drift(proj) == []


def test_an_agents_own_write_does_not_settle_another_change(proj):
    _doctor(proj)
    _config(proj, "local").write_text(LOOSE)
    done = CW.apply_edit(proj, CW.SetPairs([("lease.ttl_s", 60)]), layer="local", agent="lane-a")
    assert not done.error and _record().drift(proj) == ["approvals.auto_approve_after_retries"]


@pytest.mark.parametrize(
    "broken", ["not json", '{"said": {}, "coming": null}', '{"said": 1}', "[]"]
)
def test_an_unreadable_record_is_said_and_never_taken_for_no_change(proj, broken):
    _doctor(proj)
    _config(proj, "local").write_text(LOOSE)
    _record().path_of(proj).write_text(broken)
    for text in (_doctor(proj), run_cli(proj, "brief")[1]):
        assert "outside ddflow" in text and "config-record.json" in text


def test_a_first_record_that_cannot_be_made_is_said(proj, monkeypatch):
    def full(*_a, **_k):
        raise OSError("no space left on device")

    record = _record()
    record.path_of(proj).unlink(missing_ok=True)
    monkeypatch.setattr(record, "atomic_write", full)
    said = record.note(proj)
    assert "outside ddflow" in said and "no record" in said, said
    monkeypatch.undo()
    assert record.note(proj) == ""


@pytest.mark.parametrize("layer", ["file", "local"])
def test_a_hand_edit_during_an_approved_write_is_not_settled_by_it(proj, monkeypatch, layer):
    """The write settles what IT wrote, not what the files say a moment later."""
    from ddflow.services import reviewer_trust as RT

    _doctor(proj)
    real = RT.write

    def then_by_hand(*a, **k):
        real(*a, **k)
        by_hand = _config(proj, layer)
        by_hand.write_text((by_hand.read_text() if by_hand.exists() else "") + "\n" + LOOSE)

    monkeypatch.setattr(RT, "write", then_by_hand)
    done = CW.apply_edit(proj, CW.SetPairs([("merge.require_gates", "refuse")]), person=True)
    assert not done.error, done.error
    assert _record().drift(proj) == ["approvals.auto_approve_after_retries"]


def test_an_unreadable_config_file_is_its_own_finding(proj):
    _doctor(proj)
    _config(proj, "local").write_text("not [toml")
    assert _record().drift(proj) == []
