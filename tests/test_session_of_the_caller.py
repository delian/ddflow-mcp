"""B770d2579cb: `ddflow session prompt` run inside another lane's worktree took that lane's identity,
found the caller's own session not among the lane's, and put the operator's words into the lane's
latest conversation, of another harness."""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ddflow.api.knowledge.sessions import session_prompt
from ddflow.api.setup import hooks_plugin
from ddflow.infra.log import EventLog
from ddflow.services import agentdetect
from ddflow.services import compaction as CP
from ddflow.services import forbidden as FB
from ddflow.services import harnessreg as HR
from ddflow.services import sessions as S
from ddflow.services.lanes import launch as LN
from ddflow.services.sessions import _record as SR
from ddflow.services.swarm import projectplugin as PP

#: the module; the package exports a function by that name
HK = importlib.import_module("ddflow.api.setup.hooks")
LANE, COORD = "h-ses_lane", "h-coord-1"
CLAUDE = ["zsh", "2.1.346", "claude", "systemd"]
KILO_UNDER_CLAUDE = ["sh", "node", "kilo", "ddflow", "2.1.346", "claude"]


@pytest.fixture
def lane(repo, monkeypatch) -> EventLog:
    """The log as the lane whose worktree the caller stands in; both conversations are open."""
    for var in SR.HR.session_env_vars():
        monkeypatch.delenv(var, raising=False)
    _under(monkeypatch, CLAUDE)
    EventLog(repo, "coordinator").append("session.started", COORD, {"tool": "claude"})
    log = EventLog(repo, "lane-tick")
    log.append("session.started", LANE, {"tool": "kilo"})
    return log


def _under(monkeypatch, names: list[str]) -> None:
    monkeypatch.setattr(agentdetect, "ancestry_names", lambda pid, depth: names if depth else [])


def _says(monkeypatch, session: str) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)


def _started(log, sid: str) -> list[dict]:
    return [e.data for e in log.read_all() if e.kind == "session.started" and e.subject == sid]


def test_the_operators_words_go_to_the_callers_own_conversation(lane, repo, monkeypatch):
    _says(monkeypatch, "coord-1")
    out = session_prompt(repo, "", "ship it", agent="lane-tick")
    assert (out.data["session"], out.data["how"]) == (COORD, "harness")
    said = [e.subject for e in lane.read_all() if e.kind == "session.prompt"]
    assert said == [COORD] and len(_started(lane, COORD)) == 1  # it was open: not opened again


def test_an_id_inherited_from_the_harness_that_started_the_lane_is_not_the_lanes(lane, monkeypatch):
    """The other way round: a Kilo lane a Claude session started has that session's variable too."""
    _says(monkeypatch, "coord-1")
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")


def test_nor_when_a_hook_opened_that_conversation_under_the_lanes_identity(lane, monkeypatch):
    """A prompt hook records `hook` as the tool, never the harness: the inherited variable itself
    says whose the conversation is, and it is neither found by its id nor taken as the latest."""
    _says(monkeypatch, "coord-1")
    assert S.capture_prompt(lane, SR._cfg_of(lane), "coord-1", "hello", tool="hook") == "recorded"
    lane.append("session.started", "h-coord-9", {"tool": "hook"})
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "coord-9")
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")
    _under(monkeypatch, CLAUDE)
    assert S.resolve(lane) == ("h-coord-9", "harness")


@pytest.mark.parametrize("names", [[], ["zsh", "systemd"]], ids=["no /proc", "no harness"])
def test_a_caller_nobody_can_name_changes_nothing(lane, monkeypatch, names):
    _says(monkeypatch, "coord-1")
    _under(monkeypatch, names)
    assert S.resolve(lane) == (LANE, "latest")


def test_without_an_id_another_harnesss_conversation_is_still_not_the_callers(lane):
    sid, how = S.resolve(lane)
    assert how == "implicit" and sid != LANE


def test_a_conversation_opened_from_outside_does_not_become_the_lanes_latest(lane, monkeypatch):
    """It was opened under the lane's identity, later than the lane's own."""
    _says(monkeypatch, "coord-2")
    assert S.resolve(lane) == ("h-coord-2", "harness")
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")


def test_two_conversations_of_one_harness_are_told_apart_by_the_id(lane, repo, monkeypatch):
    other = EventLog(repo, "lane-two")
    other.append("session.started", "h-second", {"tool": "claude"})
    _says(monkeypatch, "coord-1")
    assert S.resolve(other) == (COORD, "harness")


def test_a_session_the_agent_started_itself_stays_its_own(lane, monkeypatch):
    """A subagent runs in its parent's process and has the parent's id; its session is not that."""
    _says(monkeypatch, "coord-1")
    mine = S.start(lane, SR._cfg_of(lane))
    assert S.resolve(lane) == (mine, "latest")


@pytest.mark.parametrize("ended", [False, True], ids=["never opened", "ended"])
def test_a_conversation_that_is_not_open_is_opened(lane, repo, monkeypatch, ended):
    _says(monkeypatch, "coord-2")
    if ended:
        other = EventLog(repo, "coordinator")
        other.append("session.started", "h-coord-2", {"tool": "claude"})
        other.append("session.ended", "h-coord-2", {})
    assert S.resolve(lane) == ("h-coord-2", "harness")
    last = _started(lane, "h-coord-2")[-1]
    assert last["tool"] == "claude" and bool(last.get("resumed")) is ended
    assert S.resolve(lane) == ("h-coord-2", "harness")
    assert len(_started(lane, "h-coord-2")) == (2 if ended else 1)


@pytest.mark.parametrize("ended", [False, True], ids=["open", "ended"])
def test_it_does_not_take_an_open_session_of_the_lane_for_that(lane, repo, monkeypatch, ended):
    _says(monkeypatch, "coord-1")
    lane.append("session.ended", LANE, {})
    if ended:
        EventLog(repo, "coordinator").append("session.ended", COORD, {})
    assert S.resolve(lane) == (COORD, "harness")
    assert len(_started(lane, COORD)) == (2 if ended else 1)


def test_a_hook_that_fires_twice_does_not_reopen_an_ended_conversation(lane, repo, monkeypatch):
    _says(monkeypatch, "coord-1")
    cfg = SR._cfg_of(lane)
    assert S.capture_prompt(lane, cfg, "", "ship it") == "recorded"
    EventLog(repo, "coordinator").append("session.ended", COORD, {})
    assert S.capture_prompt(lane, cfg, "", "ship it") == "duplicate"
    assert SR._is_ended(lane.read_all(), COORD)
    assert S.capture_prompt(lane, cfg, "", "and one more thing") == "recorded"
    assert not SR._is_ended(lane.read_all(), COORD)


def test_an_older_conversation_a_hook_opened_is_known_by_its_harness(lane, monkeypatch):
    """The inherited variable names another one by now, or is gone: the start event says it."""
    assert S.capture_prompt(lane, SR._cfg_of(lane), "old", "hello", tool="hook") == "recorded"
    assert _started(lane, "h-old")[-1]["harness"] == "claude"
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")
    _says(monkeypatch, "coord-7")
    assert S.resolve(lane) == (LANE, "latest")


def test_one_of_unknown_origin_is_only_for_a_harness_that_gives_no_ids(lane, monkeypatch):
    """Recorded before the harness was: Kilo would lose its own; Claude would name its own."""
    lane.append("session.started", "h-unknown", {"tool": "hook"})
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == ("h-unknown", "latest")
    _under(monkeypatch, CLAUDE)
    sid, how = S.resolve(lane)
    assert how == "implicit" and not sid.startswith("h-")


def test_words_already_captured_do_not_reopen_the_conversation(lane, repo, monkeypatch):
    """The agent repeats what the hook has recorded a moment ago: nothing is written, so nothing
    is opened. Words that are new open it."""
    _says(monkeypatch, "coord-1")
    assert S.capture_prompt(lane, SR._cfg_of(lane), "", "ship it") == "recorded"
    EventLog(repo, "coordinator").append("session.ended", COORD, {})
    out = session_prompt(repo, "", "ship it", agent="lane-tick")
    assert out.data["session"] == COORD and SR._is_ended(lane.read_all(), COORD)
    session_prompt(repo, "", "and test it", agent="lane-tick")
    assert not SR._is_ended(lane.read_all(), COORD)
    assert _started(lane, COORD)[-1]["resumed"] and _started(lane, COORD)[-1]["tool"] == "claude"


def test_a_session_the_lane_started_itself_is_not_the_callers_either(lane, repo, monkeypatch):
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    mine = S.start(lane, SR._cfg_of(lane))
    assert _started(lane, mine)[-1]["harness"] == "kilo"
    _under(monkeypatch, CLAUDE)
    _says(monkeypatch, "coord-1")
    out = session_prompt(repo, "", "ship it", agent="lane-tick")
    assert out.data["session"] == COORD


def test_a_lane_with_an_inherited_variable_keeps_to_the_one_session_it_got(lane, monkeypatch):
    """That variable makes the tool of its implicit session read `claude`: not a reason to take
    the session for somebody else's, and a new one for every write."""
    lane.append("session.ended", LANE, {})
    _says(monkeypatch, "coord-1")
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    sid, how = S.resolve(lane)
    assert how == "implicit"
    assert S.resolve(lane) == S.resolve(lane) == (sid, "latest")


def test_a_compaction_note_names_the_harness_of_the_conversation_it_opens(lane, monkeypatch):
    cfg = SR._cfg_of(lane)
    assert CP.record(lane, cfg, {"session_id": "compacted"}, ["T1"]) == "recorded"
    assert _started(lane, "h-compacted")[-1]["harness"] == "claude"
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")


def test_a_refusal_note_names_the_harness_of_the_conversation_it_opens(lane, monkeypatch):
    refusal = FB.Refusal("git push", "git push", "do not push")
    FB.record(lane, SR._cfg_of(lane), refusal, "refused", "claude")
    assert _started(lane, "h-refused")[-1]["harness"] == "claude"
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")


def test_the_note_after_a_turn_names_the_harness_of_the_conversation_it_opens(
    lane, repo, monkeypatch
):
    """The case standards traced: the stop hook opens it, the variable that named it is gone."""
    fired = SimpleNamespace(malformed=False, session_id="turned", raw={})
    HK._on_lifecycle(repo, "lane-tick", fired, None, ending=False)
    assert _started(lane, "h-turned")[-1]["harness"] == "claude"
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (LANE, "latest")


def _launched(lane, harness: str) -> str:
    """The session the launcher writes for a lane it starts, the latest of the lane."""
    request = SimpleNamespace(log=lane, agent="lane-tick", cfg=SR._cfg_of(lane), worktree=lane.root)
    template = SimpleNamespace(harness=harness, family="any", model="m")
    LN._write_author(request, template, SimpleNamespace(endpoint=None, model=""))
    return S.open_sessions(lane.read_all(), "lane-tick")[0]


@pytest.mark.parametrize("harness", ["kilo", "claude"])
def test_the_session_a_launcher_wrote_for_a_lane_is_not_the_coordinators(
    lane, repo, monkeypatch, harness
):
    """Not even when both run in one harness: the coordinator names its own conversation."""
    launched = _launched(lane, harness)
    assert _started(lane, launched)[-1]["harness"] == harness
    _says(monkeypatch, "coord-1")
    out = session_prompt(repo, "", "ship it", agent="lane-tick")
    assert out.data["session"] == COORD


def test_the_lane_itself_still_uses_the_session_its_launcher_wrote(lane, monkeypatch):
    launched = _launched(lane, "kilo")
    _says(monkeypatch, "coord-1")
    _under(monkeypatch, KILO_UNDER_CLAUDE)
    assert S.resolve(lane) == (launched, "latest")


@pytest.mark.parametrize("names", [CLAUDE, KILO_UNDER_CLAUDE], ids=["claude", "kilo"])
def test_the_older_name_of_a_harnesss_variable_is_its_own_too(lane, monkeypatch, names):
    """Its conversation was opened before the harness was recorded: only the variable names it."""
    lane.append("session.started", "h-c-1", {"tool": "hook"})
    lane.append("session.started", LANE, {"tool": "kilo", "resumed": True})
    monkeypatch.setenv("CLAUDE_SESSION_ID", "c-1")
    _under(monkeypatch, names)
    assert S.resolve(lane) == (("h-c-1", "harness") if names is CLAUDE else (LANE, "latest"))


def test_the_id_the_caller_gives_still_wins(lane, monkeypatch):
    _says(monkeypatch, "coord-1")
    assert S.resolve(lane, "S-1") == ("S-1", "explicit")


#: what each client puts into a shell call (read live: opencode 2.4.1 itself, Kilo 7.8.40 only
#: through ddflow's project plugin), and the processes above it
SHELL_ID = {
    "opencode": ("OPENCODE_SESSION_ID", ["bash", "opencode-pty", "opencode"]),
    "kilo": ("KILO_SESSION_ID", ["bash", ".kilo", "node", "kilo"]),
}


@pytest.mark.parametrize("harness", sorted(SHELL_ID))
def test_an_opencode_style_caller_writes_to_its_own_conversation(lane, repo, monkeypatch, harness):
    """B-opencode-kilo-no-session-variable: the lane's conversation is of the same harness."""
    var, above = SHELL_ID[harness]
    _under(monkeypatch, above)
    lane.append("session.started", "h-ses_other", {"tool": "hook", "harness": harness})
    monkeypatch.setenv(var, "ses_mine")
    out = session_prompt(repo, "", "ship it", agent="lane-tick")
    assert out.data["session"] == "h-ses_mine"
    assert [e.subject for e in lane.read_all() if e.kind == "session.prompt"] == ["h-ses_mine"]


@pytest.mark.parametrize("harness", sorted(SHELL_ID))
def test_the_shells_variable_names_the_session_the_prompt_hook_opened(lane, monkeypatch, harness):
    var, above = SHELL_ID[harness]
    _under(monkeypatch, above)
    cfg = SR._cfg_of(lane)
    assert S.capture_prompt(lane, cfg, "ses_mine", "hello", tool=harness) == "recorded"
    hooked = [e.subject for e in lane.read_all() if e.kind == "session.prompt"]
    assert hooked == ["h-ses_mine"]  # `resolve` would name it from the variable alone
    lane.append("session.started", "h-ses_other", {"tool": "hook", "harness": harness})
    monkeypatch.setenv(var, "ses_mine")
    assert S.resolve(lane) == ("h-ses_mine", "harness")


@pytest.mark.parametrize("harness", sorted(SHELL_ID))
@pytest.mark.parametrize(
    "outer", [{}, {"CLAUDE_CODE_SESSION_ID": "coord-1"}], ids=["alone", "nested"]
)
def test_a_variable_the_mcp_server_never_sees_does_not_key_an_identity(harness, outer):
    """The MCP server of the same session has no such variable: keyed by it, the shell would
    not find what `ddflow_identify` recorded there."""
    var, _above = SHELL_ID[harness]
    assert var in HR.session_env_vars()
    assert HR.session_fingerprint({**outer, var: "ses_mine"}) == HR.session_fingerprint(outer)


PLUGIN_DRIVER = """
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.argv[2]).href);
const h = await mod.DdflowProjectHook({ directory: "/proj" });
const out = { env: {} };
if (h["shell.env"]) {
  await h["shell.env"]({ cwd: "/proj", sessionID: "ses_mine" }, out);
  await h["shell.env"]({ cwd: "/proj" }, out);
}
console.log(JSON.stringify(out.env));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node runs the plugin")
@pytest.mark.parametrize(
    "harness, env", [("kilo", {"KILO_SESSION_ID": "ses_mine"}), ("opencode", {})]
)
def test_the_installed_plugin_gives_a_shell_its_conversation_where_the_client_does_not(
    repo, tmp_path, monkeypatch, harness, env
):
    """opencode sets its own variable; Kilo sets none, so the project plugin does."""
    monkeypatch.setattr(PP, "missing_consent", lambda *a: "")
    h = HR.get(harness)
    assert hooks_plugin.apply(repo, h, "install").exit == 0
    plugin = tmp_path / "plugin.mjs"
    plugin.write_text(PP.path_for(repo, h.hooks.file).read_text())
    driver = tmp_path / "run.mjs"
    driver.write_text(PLUGIN_DRIVER)
    got = subprocess.run(["node", str(driver), str(plugin)], capture_output=True, text=True,
                         timeout=60)  # fmt: skip
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout) == env


def test_a_variable_the_plugin_sets_is_of_the_shell_only():
    """The plugin reaches shell calls, never the MCP server: a descriptor that says otherwise
    would key the two by different identities."""
    h = HR.get("kilo")
    with pytest.raises(HR.DescriptorError, match="shell_only"):
        HR._validate_env(replace(h, env=replace(h.env, shell_only=False)), "kilo.toml")
