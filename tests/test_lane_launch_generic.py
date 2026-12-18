"""XA-lane-generic-prepare: ``lanes.launch`` starts any harness whose descriptor has a [headless]
launch template, through the same LaunchSpec/lane-driver contract as opencode and kilo.

Only the fake agent (tests/fixtures/lane_driver/fake_agent.py) ever runs: no real agent, no
model, no network. The harness under test is ``claude`` described by a PROJECT descriptor
override (``.ddflow/harnesses.d/claude.toml``), so the test does not depend on what the shipped
descriptor records.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import paths
from ddflow.services import harnessreg as HR
from ddflow.services import modelreg
from ddflow.services.lane_driver import Result
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR
from ddflow.services.swarm import conformance as cf
from ddflow.services.swarm import score

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log

FAKE_AGENT = Path(__file__).resolve().parent / "fixtures" / "lane_driver" / "fake_agent.py"
EXAMPLE = paths.package_dir() / "models" / "routes" / "local.example.toml"
SECRET = "sk-test-0123456789abcdef"
#: What the fake `claude` prints: a recording in the shape the stream rules below map.
RECORDING = (
    json.dumps({"type": "system", "subtype": "init", "session_id": "s-1"})
    + "\n"
    + json.dumps({"type": "result", "usage": {"total_tokens": 42}})
    + "\n"
)
STREAM_RULES = """\
[[rule]]
emit = "started"
when = { path = "type", equals = "system" }
fields = { session = "session_id" }

[[rule]]
emit = "usage"
when = { path = "type", equals = "result" }
fields = { tokens = "usage.total_tokens" }
"""
#: A claude -p shaped descriptor, a project override. Every launch fact is a descriptor value.
CLAUDE = """\
id = "claude"
rank = {rank}
family = "claude-code"
title = "Claude Code"
delta = "claude-code.md"

[mcp]
path = ".mcp.json"
shape = "mcpServers"

[hooks]
style = "claude"
file = ".claude/settings.json"
emitter = "plain"
block = "exit2"
session_id = "session_id"

[hooks.events]
pre_tool = "PreToolUse"
stop = "Stop"

[detect]
process_names = ["claude"]

[headless]
argv = ["claude", "-p"]
model_flag = "--model"
mcp_flag = "--mcp-config"
max_turns_flag = "--max-turns"
effort_flag = "--effort"
output_flag = "--output-format"
output_format = "stream-json"
resume_flag = "--resume"
base_url_env = "ANTHROPIC_BASE_URL"
autonomy = "unattended"
{extra}
[verified]
date = "2026-11-14"
sources = ["test fixture"]

[autonomy]
profiles = {{ unattended = "--permission-mode acceptEdits", readonly = "--permission-mode plan" }}
"""
WRAPPER = """#!{py}
import json, os, sys
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
json.dump({{"argv": sys.argv[1:], "agent": os.environ.get("DDFLOW_AGENT"),
           "key": os.environ.get("LAN_ENDPOINT_KEY"), "home": os.environ.get("HOME")}},
          open({rec!r}, "w"))
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}, "--read-stdin"])
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", SECRET)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture
def tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "git", "init", "-q")
    sh(repo, "git", "config", "user.email", "a@b.c")
    sh(repo, "git", "config", "user.name", "a")
    (repo / ".git" / "info" / "exclude").write_text(".ddflow/\n")
    (repo / "a.txt").write_text("a")
    sh(repo, "git", "add", ".")
    sh(repo, "git", "commit", "-qm", "init")
    wt = tmp_path / "lane-wt"
    sh(repo, "git", "worktree", "add", "-q", "-b", "lane", str(wt))
    return repo, wt, tmp_path / "lane-home"


def descriptor(repo: Path, text: str | None = None, **fmt) -> None:
    """Write the project override of ``claude`` (default: the full claude -p shaped one)."""
    rank = HR.get("claude").rank
    d = repo / ".ddflow" / "harnesses.d"
    d.mkdir(parents=True, exist_ok=True)
    (d / "claude.toml").write_text((text or CLAUDE).format(rank=rank, extra=fmt.get("extra", "")))


def streams(repo: Path, text: str = STREAM_RULES, name: str = "claude") -> None:
    d = repo / Config().lanes.stream_rules_dir
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.toml").write_text(text)


def tpl(**kw) -> T.Template:
    base = {"name": "cl", "harness": "claude", "route": "lan-vllm", "family": "deepseek",
            "budget_usd": 1.0, "trust": 1, "price_in": 1.0, "price_out": 2.0}  # fmt: skip
    return T.Template(**{**base, **kw})


def state(*approved: T.Template):
    log = Log()
    log.task("X-1", "src/a/*.py")
    for t in approved:
        log.add("approval.granted", t.subject, "op", T0, digest=t.digest(), human=True,
                user="op", host="h", token_hash="", note="")  # fmt: skip
    return fold(list(log.events), strict=False)


def cat(tmp_path):
    t = EXAMPLE.read_text().replace('s = "unverified"', 's = "verified"')
    (tmp_path / "models.toml").write_text(t)
    return modelreg.load(local_dir=tmp_path)


def fake_claude(tmp_path) -> OC.Binary:
    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    p = d / "claude"
    p.write_text(
        WRAPPER.format(
            py=sys.executable, rec=str(tmp_path / "record.json"), fake=str(FAKE_AGENT),
            recording=str(tmp_path / "recording.jsonl"),
        )
    )  # fmt: skip
    p.chmod(0o755)
    (tmp_path / "recording.jsonl").write_text(RECORDING)
    return OC.Binary("claude", str(p), "2.1.0", True)


def request(tmp_path, tree, t=None, **kw):
    repo, wt, home = tree
    t = t or tpl()
    cfg = Config()
    cfg.swarm.launch_enabled = True
    args = {"template": t, "item": "X-1", "agent": "lane-7", "repo": repo, "worktree": wt,
            "home": home, "state": state(t), "cat": cat(tmp_path), "cfg": cfg,
            "binary": fake_claude(tmp_path), "world": score.World()}  # fmt: skip
    args.update(kw)
    return LN.Request(**args)


# --- the falsifier: today a harness other than opencode and kilo is refused -------------------


def test_a_template_for_a_harness_with_a_headless_template_is_valid(tree):
    repo, _, _ = tree
    descriptor(repo)
    assert T.problems(tpl(), root=repo) == []


def test_a_harness_without_a_headless_template_is_refused_naming_the_next_call(tree):
    repo, _, _ = tree
    descriptor(repo, CLAUDE.split("[headless]", maxsplit=1)[0] + CLAUDE.split("{extra}")[1])
    bad = T.problems(tpl(), root=repo)
    assert len(bad) == 1 and "harness 'claude'" in bad[0]
    assert "[headless]" in bad[0] and ".ddflow/harnesses.d/claude.toml" in bad[0]
    assert "ddflow harness show claude" in bad[0]


def test_an_unknown_harness_is_refused_naming_where_a_descriptor_goes(tree):
    repo, _, _ = tree
    bad = T.problems(tpl(harness="nonesuch"), root=repo)
    assert len(bad) == 1 and "no harness descriptor for 'nonesuch'" in bad[0]
    assert ".ddflow/harnesses.d/nonesuch.toml" in bad[0]


def test_launch_templates_are_read_with_the_project_descriptors(tree):
    repo, _, _ = tree
    descriptor(repo)
    f = repo / ".ddflow" / "local" / "lane-templates.toml"
    f.parent.mkdir(parents=True)
    f.write_text(
        '[template.cl]\nharness="claude"\nroute="r"\nfamily="x"\nbudget_usd=1.0\n'
        'autonomy="readonly"\neffort="high"\nmax_turns=7\n'
    )
    got, notes = T.load(f)
    assert notes == [] and got["cl"].autonomy == "readonly" and got["cl"].max_turns == 7
    assert T.project_of(f) == repo.resolve()


# --- launch through the generic prepare -------------------------------------------------------


def test_an_approved_claude_template_launches_against_the_fake_agent(tmp_path, tree):
    repo, wt, home = tree
    descriptor(repo)
    streams(repo)
    r = LN.launch(request(tmp_path, tree))
    assert isinstance(r, LN.Launched), r
    assert r.driver is not None and r.handle.transport == "process-headless"
    evs = list(r.driver.events(r.handle, idle_s=5))
    names = [e.event for e in evs]
    assert names == ["started", "usage"], names
    r.driver.stop(r.handle)
    seen = json.loads((tmp_path / "record.json").read_text())
    argv = seen["argv"]
    assert argv[:3] == ["-p", "--model", "SERVED-MODEL-ID"]
    assert argv[3] == "--mcp-config" and argv[5:9] == [
        "--permission-mode", "acceptEdits", "--output-format", "stream-json",
    ]  # fmt: skip
    mcp_file = Path(argv[argv.index("--mcp-config") + 1])
    assert mcp_file.is_file() and home in mcp_file.parents  # private, under the lane home
    doc = json.loads(mcp_file.read_text())
    entry = doc["mcpServers"]["ddflow"]
    assert "--agent=lane-7" in entry["args"] and entry["env"] == {"DDFLOW_AGENT": "lane-7"}
    assert str(wt) in entry["args"]  # the lane's WORKTREE, not the primary (B7d091d0f35)
    assert (mcp_file.stat().st_mode & 0o777) == 0o600
    assert seen["agent"] == "lane-7" and seen["key"] == SECRET  # the route's key by env name
    assert seen["home"] == str(home)  # private HOME
    assert SECRET not in repr(r) and SECRET not in r.decision_note
    assert "ddflow-record" in r.prep.spec.prompt and "lane-7" in r.prep.spec.prompt
    assert "--settings" in argv  # the descriptor's hook door (claude settings-arg)
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_the_fake_agent_sees_the_prompt_on_stdin_and_the_stream_maps_to_events(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo)
    # one extra rule maps the fake agent's `--read-stdin` echo, so the test OBSERVES stdin
    streams(
        repo,
        STREAM_RULES
        + '\n[[rule]]\nemit = "settled"\nwhen = { path = "type", equals = "stdin" }\n'
        + 'fields = { text = "text" }\n',
    )
    r = LN.launch(request(tmp_path, tree))
    assert isinstance(r, LN.Launched), r
    evs = list(r.driver.events(r.handle, idle_s=5))
    assert [e.event for e in evs] == ["settled", "started", "usage"], evs
    stdin = evs[0].fields["text"]
    assert stdin.startswith("# ddflow lane lane-7")  # the lane's instructions come first
    assert str(tree[1]) in stdin  # ... naming its worktree
    assert evs[1].fields == {"session": "s-1"} and evs[2].fields == {"tokens": 42}
    assert "usage" in r.handle.capabilities
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_conformance_level_one_passes_for_a_stub_with_a_descriptor(tmp_path, tree):
    repo, wt, home = tree
    descriptor(repo)
    streams(repo)
    req = request(tmp_path, tree)
    ext = PR.resolve("claude", repo)
    assert not isinstance(ext, Result)
    prep = ext.prepare(
        PR.PrepareRequest(
            harness="claude", cat=req.cat, route="lan-vllm", repo=repo, worktree=wt, home=home,
            agent="lane-7", prompt="do it", item="X-1", state=req.state, model="", cfg=req.cfg,
            binary=req.binary, template=req.template,
        )
    )  # fmt: skip
    assert not isinstance(prep, (Result, type(None))), prep
    p = cf.Params(min_accuracy=0.9, min_calls=3, idle_s=3.0, lease_wait_s=1.0,
                  tools=frozenset({"claim"}))  # fmt: skip
    rep = ext.conformance(prep, p)
    assert {o.check: o.status for o in rep.outcomes}["launch"] == cf.PASSED
    assert rep.level >= 1
    ext.cleanup(home)


def test_a_lane_that_cannot_start_is_cleaned_up_and_refused(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo)
    req = request(tmp_path, tree, binary=OC.Binary("claude", "/nonexistent/claude", "1", True))
    r = LN.launch(req)
    assert isinstance(r, LN.Refused), r
    assert not (home / "ddflow-lane").exists()  # the private files were removed


def test_a_binary_of_another_harness_is_refused_for_a_generic_template(tmp_path, tree):
    repo, _, _ = tree
    descriptor(repo)
    r = LN.launch(request(tmp_path, tree, binary=OC.Binary("kilo", "/x/kilo", "1", True)))
    assert isinstance(r, LN.Refused) and "approved template's harness" in r.reasons[0]


# --- the descriptor's gaps stay refusals (unavailable is never imitated) ----------------------


def _refusal(tmp_path, tree, text=None, t=None, **fmt):
    repo, _, _ = tree
    descriptor(repo, text, **fmt)
    streams(repo)
    r = LN.launch(request(tmp_path, tree, t=t))
    assert isinstance(r, LN.Refused), r
    return " ".join(r.reasons)


def test_no_mcp_flag_refuses_and_names_the_descriptor_key(tmp_path, tree):
    why = _refusal(tmp_path, tree, CLAUDE.replace('mcp_flag = "--mcp-config"\n', ""))
    assert "mcp_flag" in why and ".ddflow/harnesses.d/claude.toml" in why


def test_no_model_flag_refuses_rather_than_guessing(tmp_path, tree):
    why = _refusal(tmp_path, tree, CLAUDE.replace('model_flag = "--model"\n', ""))
    assert "no flag for model" in why


def test_no_autonomy_profile_refuses_an_unattended_lane(tmp_path, tree):
    why = _refusal(tmp_path, tree, CLAUDE.replace('autonomy = "unattended"\n', ""))
    assert "autonomy" in why and "permission prompt" in why


def test_a_template_autonomy_profile_overrides_the_descriptor_default(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    r = LN.launch(request(tmp_path, tree, t=tpl(autonomy="readonly")))
    assert isinstance(r, LN.Launched), r
    flags = r.prep.spec.argv
    assert flags[flags.index("--permission-mode") + 1] == "plan"
    assert "acceptEdits" not in flags
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_template_fields_the_descriptor_cannot_honour_are_refused_before_approval(tree):
    repo, _, _ = tree
    descriptor(repo, CLAUDE.replace('effort_flag = "--effort"\n', ""))
    bad = T.problems(tpl(effort="high", autonomy="yolo"), root=repo)
    assert len(bad) == 2
    assert any("effort_flag" in b for b in bad) and any("'yolo'" in b for b in bad)
    assert T.problems(tpl(max_turns=3, autonomy="readonly"), root=repo) == []


def test_a_template_effort_is_honoured_by_an_effort_suffix_instead_of_a_flag(tree):
    repo, _, _ = tree
    descriptor(repo, CLAUDE.replace('effort_flag = "--effort"\n', 'effort_suffix = "@"\n'))
    assert T.problems(tpl(effort="high", autonomy="readonly"), root=repo) == []


def test_a_malformed_project_descriptor_is_named_not_reported_missing(tree):
    repo, _, _ = tree
    descriptor(repo, "id = 'claude'\nthis is not toml")
    bad = T.problems(tpl(), root=repo)
    assert len(bad) == 1 and "cannot be read" in bad[0] and "claude.toml" in bad[0]
    assert "add .ddflow" not in bad[0]


def test_select_binary_searches_the_path_it_is_given(tmp_path, tree):
    repo, _, _ = tree
    descriptor(repo)
    exe = tmp_path / "pbin" / "claude"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    got = PR.select_binary("claude", repo, environ={"PATH": str(exe.parent)}, version=lambda p: "9")
    assert not isinstance(got, Result) and got.path == str(exe) and got.name == "claude"
    bare = PR.select_binary("claude", repo, environ={"PATH": str(tmp_path / "none")})
    assert isinstance(bare, Result) and "DDFLOW_CLAUDE_BIN" in bare.detail
    # an explicitly empty PATH is honoured: the process PATH is never consulted instead
    seen = []
    empty = PR.select_binary(
        "claude", repo, environ={"PATH": ""},
        which=lambda n, path=None: seen.append(path),
    )  # fmt: skip
    assert isinstance(empty, Result) and seen[0] == ""


def test_an_autonomy_profile_the_descriptor_lacks_refuses(tmp_path, tree):
    why = _refusal(tmp_path, tree, t=tpl(autonomy="yolo"))
    assert "yolo" in why and "[autonomy]" in why


def test_effort_and_max_turns_reach_the_argv_from_the_descriptor_flags(tmp_path, tree):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    r = LN.launch(request(tmp_path, tree, t=tpl(effort="high", max_turns=9)))
    assert isinstance(r, LN.Launched), r
    assert r.prep.spec.values["effort"] == "high" and r.prep.spec.values["max_turns"] == "9"
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    argv = json.loads((tmp_path / "record.json").read_text())["argv"]
    assert argv[argv.index("--effort") + 1] == "high"
    assert argv[argv.index("--max-turns") + 1] == "9"
    r.release()
    PR.resolve("claude", repo).cleanup(home)


# --- the stream rules (a project file until the descriptor carries them) -----------------------


def test_an_empty_stream_rules_file_launches_with_no_events_and_says_so(tmp_path, tree):
    """A project file with no rule replaces the packaged claude rules (AA-claude-stream-rules):
    the lane launches, reports no events and advertises no usage."""
    repo, _, home = tree
    descriptor(repo)
    streams(repo, "")
    r = LN.launch(request(tmp_path, tree))
    assert isinstance(r, LN.Launched), r
    assert r.prep.spec.stream_rules == ()
    assert any("stream rules" in n for n in r.prep.notes)
    assert "usage" not in r.handle.capabilities and "tool_events" not in r.handle.capabilities
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_a_malformed_stream_rules_file_refuses_naming_the_file(tmp_path, tree):
    repo, _, _ = tree
    descriptor(repo)
    streams(repo, '[[rule]]\nemit = "nonsense"\nwhen = { path = "t", equals = "x" }\n')
    r = LN.launch(request(tmp_path, tree))
    assert isinstance(r, LN.Refused) and "claude.toml" in " ".join(r.reasons)


def test_the_stream_rules_directory_is_a_knob_with_a_safe_default():
    cfg = Config()
    assert cfg.lanes.stream_rules_dir == ".ddflow/streams.d"


# --- opencode and kilo are unchanged ----------------------------------------------------------


def test_opencode_and_kilo_are_registered_extensions_not_agent_literals():
    for name in OC.BINARIES:
        ext = PR.resolve(name)
        assert not isinstance(ext, Result) and ext.transport == OC.TRANSPORT
        assert T.problems(replace(tpl(), harness=name)) == []


def test_an_existing_template_keeps_its_digest_and_body():
    t = tpl(harness="kilo", name="ds")
    assert t.digest() == "a8b1610cc32d7b2b"
    assert t.canonical() == (
        '{"budget_usd":1.0,"family":"deepseek","harness":"kilo","kinds":[],"local":false,'
        '"min_hooks":"detect","model":"","name":"ds","price_in":1.0,"price_out":2.0,'
        '"route":"lan-vllm","trust":1}'
    )
    assert "autonomy" not in t.body() and "max_turns" not in t.body()
    assert tpl(harness="kilo", autonomy="x").digest() != t.digest()


def test_an_extension_harness_refuses_the_generic_only_template_fields():
    bad = T.problems(tpl(harness=next(iter(OC.BINARIES)), autonomy="readonly", max_turns=3))
    assert bad and all("autonomy" in b or "max_turns" in b for b in bad)


def test_a_hyphenated_harness_id_names_a_usable_override_variable():
    assert PR._env_name("my-harness") == "MY_HARNESS"


def test_project_of_collapses_dots_by_name_and_keeps_a_symlinked_ddflow(tmp_path, monkeypatch):
    proj, other = tmp_path / "proj", tmp_path / "other"
    (proj / ".ddflow").mkdir(parents=True)
    other.mkdir()
    monkeypatch.chdir(proj)
    # `..` leaves the project: the file is not under it, whatever the raw parents say
    assert T.project_of(Path("../other/lane-templates.toml")) != proj
    assert T.project_of(Path("sub/../x.toml")) == proj
    real = tmp_path / "shared"
    real.mkdir()
    (other / ".ddflow").symlink_to(real)  # a symlinked .ddflow counts, it is not resolved
    assert T.project_of(other / ".ddflow" / "local" / "t.toml") == other


def test_a_tilde_override_without_a_home_in_the_mapping_is_expanded_not_taken_literally(
    tmp_path, tree
):
    repo, _, _ = tree
    descriptor(repo)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "claude").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "claude").chmod(0o755)
    got = PR.select_binary(
        "claude", repo, version=lambda p: "1",
        environ={"PATH": "", "DDFLOW_CLAUDE_BIN": "~/bin/claude", "HOME": str(tmp_path)},
    )  # fmt: skip
    assert not isinstance(got, Result) and got.path == str(tmp_path / "bin" / "claude")


def test_the_shipped_claude_descriptor_launches_against_the_fake_agent(tmp_path, tree):
    """No project override: the descriptor ddflow ships for claude (XA-headless-facts-claude-kilo)
    is enough for the generic prepare. Only the fake agent runs."""
    repo, _, home = tree
    assert T.problems(tpl(), root=repo) == []
    streams(repo)
    r = LN.launch(request(tmp_path, tree))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    argv = json.loads((tmp_path / "record.json").read_text())["argv"]
    assert argv[0] == "-p" and "--model" in argv and "--mcp-config" in argv
    r.release()
    PR.resolve("claude", repo).cleanup(home)


def test_a_tilde_override_with_no_home_in_the_mapping_uses_the_process_home(
    tmp_path, tree, monkeypatch
):
    repo, _, _ = tree
    descriptor(repo)
    (tmp_path / "bin").mkdir(exist_ok=True)
    (tmp_path / "bin" / "claude").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "claude").chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    got = PR.select_binary(
        "claude", repo, version=lambda p: "1",
        environ={"PATH": "", "DDFLOW_CLAUDE_BIN": "~/bin/claude"},
    )  # fmt: skip
    assert not isinstance(got, Result) and got.path == str(tmp_path / "bin" / "claude")
    # and a HOME in the mapping wins over the process's: only `other` holds a claude
    other = tmp_path / "other"
    other.mkdir()
    (other / "claude").write_text("#!/bin/sh\n")
    (other / "claude").chmod(0o755)
    got = PR.select_binary(
        "claude", repo, version=lambda p: "1",
        environ={"PATH": "", "DDFLOW_CLAUDE_BIN": "~/claude", "HOME": str(other)},
    )  # fmt: skip
    assert not isinstance(got, Result) and got.path == str(other / "claude")
