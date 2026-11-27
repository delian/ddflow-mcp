"""AA-lane-native-auth: a lane may use its harness's own login, READ-ONLY, once a PERSON consented
for THAT harness (D-any-to-any-answers-2026-11-26; operator consent for claude 2026-11-26).

The falsifier: before this item a template had no `auth` field, a lane needed a model-catalog
route, and lane_headless gave the lane a private HOME with nothing in it, so a claude lane could
not use the operator's Claude login at all.

Only fakes run: a fake home with a fake login file, the fake agent behind a `claude` wrapper.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.config._errors import InvalidValue
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval
from ddflow.services.lanes import auth as AU
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import prepare as PR

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lanes_fixture import T0, Log, iso
from test_lane_launch_generic import FAKE_AGENT, SECRET, cat, descriptor, streams


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    for v in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "DDFLOW_AGENT"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LAN_ENDPOINT_KEY", SECRET)  # the route template's key, by env name


@pytest.fixture
def tree(tmp_path):
    """A repository with one linked worktree and the lane's (not yet made) private home."""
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


LOGIN = "FAKE-LOGIN-0"  # not a credential: the fake home's login file
REL = ".claude/.credentials.json"
#: A fake `claude`: records what its HOME holds at the login path, then replays one line.
WRAPPER = """#!{py}
import json, os, stat, sys
if "--version" in sys.argv:
    print("2.1.0"); sys.exit(0)
p = os.path.join(os.environ["HOME"], {rel!r})
seen = {{"home": os.environ["HOME"], "argv": sys.argv[1:],
        "login": open(p).read() if os.path.exists(p) else None,
        "mode": oct(stat.S_IMODE(os.stat(p).st_mode)) if os.path.exists(p) else None}}
json.dump(seen, open({rec!r}, "w"))
os.execv({py!r}, [{py!r}, {fake!r}, {recording!r}])
"""


class Rec:
    """A log `approval.grant` can append to and `fold` can read."""

    def __init__(self, base: Log | None = None) -> None:
        self.log = base or Log()

    def append(self, kind, subject, data):
        self.add(kind, subject, "op", data)

    def add(self, kind, subject, agent, data):
        e = Event(kind=kind, subject=subject, data=dict(data), agent=agent,
                  lamport=len(self.log.events) + 1, ts=iso(T0 + len(self.log.events)))  # fmt: skip
        self.log.events.append(Event(**{**e.__dict__, "id": e.compute_id()}))

    def state(self):
        return fold(list(self.log.events), strict=False)


@pytest.fixture
def person(monkeypatch):
    monkeypatch.setattr(approval, "agent_marker", lambda who="": "")


@pytest.fixture
def real_home(tmp_path, monkeypatch):
    h = tmp_path / "real-home"
    (h / ".claude").mkdir(parents=True)
    (h / REL).write_text(LOGIN)
    monkeypatch.setenv("HOME", str(h))
    return h


def cfg_with(files=("~/" + REL,)) -> Config:
    cfg = Config()
    cfg.swarm.launch_enabled = True
    cfg.lanes.auth = {"claude": list(files)}
    return cfg


def tpl(**kw) -> T.Template:
    base = {"name": "cl-login", "harness": "claude", "route": "", "family": "anthropic",
            "budget_usd": 1.0, "trust": 1, "auth": AU.HARNESS_LOGIN,
            "price_in": 3.0, "price_out": 15.0}  # the operator's estimate: the budget stays enforced  # fmt: skip
    return T.Template(**{**base, **kw})


# --- the consent: per harness, a person's, bound to the list, revocable ------------------------


def test_no_consent_is_no_and_names_the_person_command():
    v = AU.consent(Rec().state(), "claude", ("~/" + REL,))
    assert not v.ok and "ddflow lanes approve auth:claude" in v.why


def test_an_agent_cannot_consent():
    rec = Rec()
    with pytest.raises(approval.ApprovalRefused):
        AU.grant(rec, "claude", ("~/" + REL,), requested_agent="impl-x")
    assert rec.log.events == []


def test_a_person_consents_to_exactly_the_list(person):
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    assert AU.consent(rec.state(), "claude", ("~/" + REL,)).ok
    changed = AU.consent(rec.state(), "claude", ("~/" + REL, "~/.claude.json"))
    assert not changed.ok and "changed since" in changed.why


def test_consent_is_per_harness_never_blanket(person):
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    assert not AU.consent(rec.state(), "codex", ("~/" + REL,)).ok


def test_a_revocation_withdraws_it_and_a_new_grant_restores_it(person):
    rec = Rec()
    files = ("~/" + REL,)
    AU.grant(rec, "claude", files)
    AU.revoke(rec, "claude")
    v = AU.consent(rec.state(), "claude", files)
    assert not v.ok and "revoked" in v.why
    AU.grant(rec, "claude", files)
    assert AU.consent(rec.state(), "claude", files).ok


def test_an_empty_list_cannot_be_consented(person):
    with pytest.raises(approval.ApprovalRefused):
        AU.grant(Rec(), "claude", ())


def test_a_grant_made_by_hand_without_the_human_mark_consents_nothing():
    rec = Rec()
    rec.add("approval.granted", AU.subject("claude"), "impl",
            {"subject": AU.subject("claude"), "digest": AU.digest("claude", ["~/" + REL]),
             "user": "impl", "host": "h", "human": False, "note": ""})  # fmt: skip
    assert not AU.consent(rec.state(), "claude", ("~/" + REL,)).ok


# --- the copy: read-only, inside the lane home, never the real home ---------------------------


def test_place_copies_read_only_and_never_writes_the_real_home(tmp_path, real_home):
    before = sorted(p.name for p in real_home.rglob("*"))
    lane = tmp_path / "lane-home"
    got = AU.place(lane, lane / PR.PRIVATE_DIR, ("~/" + REL,), real_home)
    assert got == (REL,)
    copy = lane / REL
    assert copy.read_text() == LOGIN and (copy.stat().st_mode & 0o777) == 0o400
    assert sorted(p.name for p in real_home.rglob("*")) == before
    assert (real_home / REL).read_text() == LOGIN
    assert AU.remove(lane, lane / PR.PRIVATE_DIR) == 1 and not copy.exists()


@pytest.mark.parametrize("bad", ["/etc/hostname", "~/../outside", "relative/path"])
def test_a_path_outside_the_home_is_refused(tmp_path, real_home, bad):
    with pytest.raises(AU.AuthError):
        AU.place(tmp_path / "lane", tmp_path / "lane" / "p", (bad,), real_home)


def test_a_missing_file_is_refused_by_name(tmp_path, real_home):
    with pytest.raises(AU.AuthError, match="no such file"):
        AU.place(tmp_path / "lane", tmp_path / "lane" / "p", ("~/.nope",), real_home)


def test_the_real_home_as_the_lane_home_is_refused(real_home):
    with pytest.raises(AU.AuthError, match="real home"):
        AU.place(real_home, real_home / "p", ("~/" + REL,), real_home)


# --- the template ---------------------------------------------------------------------------


def test_a_route_template_keeps_its_digest():
    """`auth` at its default stays out of the canonical form: approvals made before survive."""
    t = T.Template(name="a", harness="claude", route="r", family="x", budget_usd=1.0)
    assert "auth" not in t.canonical()


def test_harness_login_may_leave_the_route_empty_and_is_in_the_digest(tree):
    repo, _, _ = tree
    descriptor(repo)
    assert T.problems(tpl(), root=repo) == []
    assert "harness_login" in tpl().canonical()
    assert "route is empty" in " ".join(T.problems(tpl(auth=AU.ROUTE), root=repo))


def test_an_unknown_auth_mode_is_refused(tree):
    repo, _, _ = tree
    descriptor(repo)
    assert any("auth must be one of" in p for p in T.problems(tpl(auth="magic"), root=repo))


def test_a_registered_extension_refuses_harness_login(tree):
    repo, _, _ = tree
    bad = T.problems(tpl(harness="kilo", route="r"), root=repo)
    assert any("auth" in p and "not supported" in p for p in bad)


def test_the_committed_config_cannot_set_the_auth_table_and_the_local_layer_can(tmp_path):
    """A cloned project must not make ddflow read a credential: operator-only."""
    (tmp_path / ".ddflow" / "local").mkdir(parents=True)
    (tmp_path / ".ddflow" / "config.toml").write_text('[lanes.auth]\nclaude = ["~/.x"]\n')
    with pytest.raises(InvalidValue, match="operator-only"):
        Config.load(tmp_path)
    (tmp_path / ".ddflow" / "config.toml").write_text("")
    (tmp_path / ".ddflow" / "local" / "config.toml").write_text('[lanes.auth]\nclaude = ["~/.x"]\n')
    assert Config.load(tmp_path).lanes.auth == {"claude": ["~/.x"]}


# --- the launch -------------------------------------------------------------------------------


def _fake_claude(tmp_path):
    from ddflow.services.lanes import opencode as OC

    d = tmp_path / "bin"
    d.mkdir(exist_ok=True)
    (tmp_path / "recording.jsonl").write_text(
        '{"type":"system","subtype":"init","session_id":"s"}\n'
    )
    p = d / "claude"
    p.write_text(WRAPPER.format(py=sys.executable, rel=REL, rec=str(tmp_path / "seen.json"),
                                fake=str(FAKE_AGENT), recording=str(tmp_path / "recording.jsonl")))  # fmt: skip
    p.chmod(0o755)
    return OC.Binary("claude", str(p), "2.1.0", True)


def _request(tmp_path, tree, t, rec, cfg):
    from ddflow.services.swarm import score

    repo, wt, home = tree
    rec.log.task("X-1", "src/a/*.py")
    rec.add("approval.granted", t.subject, "op", {"subject": t.subject, "digest": t.digest(),
            "human": True, "user": "op", "host": "h", "note": ""})  # fmt: skip
    return LN.Request(template=t, item="X-1", agent="lane-7", repo=repo, worktree=wt, home=home,
                      state=rec.state(), cat=cat(tmp_path), cfg=cfg, binary=_fake_claude(tmp_path),
                      world=score.World())  # fmt: skip


def test_a_consented_claude_login_reaches_the_lane_read_only(tmp_path, tree, real_home, person):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    r = LN.launch(_request(tmp_path, tree, tpl(), rec, cfg_with()))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["home"] == str(home) and seen["login"] == LOGIN and seen["mode"] == "0o400"
    note = " ".join(r.prep.notes)
    assert REL in note and LOGIN not in note and LOGIN not in repr(r)
    assert (real_home / REL).read_text() == LOGIN
    r.release()
    PR.resolve("claude", repo).cleanup(home)
    assert not (home / REL).exists()


def test_without_consent_the_lane_does_not_start_and_nothing_is_copied(tmp_path, tree, real_home):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    r = LN.launch(_request(tmp_path, tree, tpl(), Rec(), cfg_with()))
    assert isinstance(r, LN.Refused)
    assert "ddflow lanes approve auth:claude" in " ".join(r.reasons)
    assert not (home / REL).exists() and not (tmp_path / "seen.json").exists()


def test_a_revoked_consent_stops_the_next_launch(tmp_path, tree, real_home, person):
    repo, _, _home = tree
    descriptor(repo)
    streams(repo)
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    AU.revoke(rec, "claude")
    r = LN.launch(_request(tmp_path, tree, tpl(), rec, cfg_with()))
    assert isinstance(r, LN.Refused) and "revoked" in " ".join(r.reasons)


def test_a_route_template_copies_no_login(tmp_path, tree, real_home, person):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    t = tpl(route="lan-vllm", auth=AU.ROUTE, family="deepseek", price_in=1.0, price_out=2.0)
    r = LN.launch(_request(tmp_path, tree, t, rec, cfg_with()))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    assert json.loads((tmp_path / "seen.json").read_text())["login"] is None
    r.release()
    PR.resolve("claude", repo).cleanup(home)


# --- doctor --------------------------------------------------------------------------------


def test_doctor_lists_every_pass_through_and_its_consent(person):
    rec = Rec()
    table = {"claude": ["~/" + REL], "codex": ["~/.codex/auth.json"]}
    AU.grant(rec, "claude", table["claude"])
    notes = AU.doctor_notes(table, rec.state())
    assert len(notes) == 2
    claude = next(n for n in notes if " claude:" in n)
    codex = next(n for n in notes if " codex:" in n)
    assert "CONSENTED" in claude and REL in claude
    assert "NOT consented" in codex
    AU.revoke(rec, "claude")
    assert "NOT consented" in AU.doctor_notes(table, rec.state())[0]


def test_doctor_says_nothing_when_no_harness_login_is_set():
    assert AU.doctor_notes({}, Rec().state()) == []


# --- the surfaces: `ddflow lanes approve auth:<harness>` (CLI) / ddflow_lanes view=approve (MCP) ---


def _auth_project(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text('[lanes.auth]\nclaude = ["~/.claude/.credentials.json"]\n')
    return run_cli


def test_lanes_approve_auth_is_a_persons_act(repo, monkeypatch):
    """Bf20d280302: every marker of an agent refuses the consent and its revocation. (With no
    marker at all the caller is the person, B317f564e82: the next test.)"""
    run_cli = _auth_project(repo)
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
    for name in ("auth:claude", "revoke-auth:claude"):
        code, out, err = run_cli(repo, "lanes", "approve", name, agent="impl-x")
        assert code == 3 and "person's act" in err and "--agent impl-x" in err, (name, out, err)
    for var, value in (("DDFLOW_AGENT", "impl-y"), ("CLAUDECODE", "1")):
        monkeypatch.setenv(var, value)
        for name in ("auth:claude", "revoke-auth:claude"):
            code, out, err = run_cli(repo, "lanes", "approve", name)
            assert code == 3 and "person's act" in err and var in err, (var, name, out, err)
        monkeypatch.delenv(var)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert not AU.consent(state, "claude", ["~/.claude/.credentials.json"]).ok


def test_a_markerless_cli_call_records_the_consent_as_a_person(repo, monkeypatch):
    run_cli = _auth_project(repo)
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
    code, out, err = run_cli(repo, "lanes", "approve", "auth:claude")
    assert code == 0 and "consented" in out and " by " in out, (out, err)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert AU.consent(state, "claude", ["~/.claude/.credentials.json"]).ok


def test_a_person_consents_and_revokes_through_the_lanes_view(repo, person):
    from conftest import run_cli

    from ddflow.api import lane_views
    from ddflow.api._base import _load

    run_cli(repo, "init")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text('[lanes.auth]\nclaude = ["~/.claude/.credentials.json"]\n')
    log, cfg, st = _load(repo, "")
    got = lane_views.lane_template_approve(repo, "auth:claude", cfg, log, st)
    assert got.ok and "consented" in got.data["text"]
    _, _, st = _load(repo, "")
    assert AU.consent(st, "claude", AU.files_for(cfg.lanes.auth, "claude")).ok
    got = lane_views.lane_template_approve(repo, "revoke-auth:claude", cfg, log, st)
    assert got.ok and "revoked" in got.data["text"]
    _, _, st = _load(repo, "")
    assert not AU.consent(st, "claude", AU.files_for(cfg.lanes.auth, "claude")).ok


def test_doctor_names_the_pass_through(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "config.toml").write_text('[lanes.auth]\nclaude = ["~/.claude/.credentials.json"]\n')
    _code, out, err = run_cli(repo, "doctor")
    assert "lane login pass-through claude: NOT consented" in out + err


# --- review round 1: symlinks, stale copies, half-way failures, the env port ------------------


def test_a_symlink_inside_the_real_home_pointing_outside_is_refused(tmp_path, real_home):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "token").write_text("not-the-operators")
    (real_home / ".app").symlink_to(outside)
    with pytest.raises(AU.AuthError, match="not under the home"):
        AU.place(tmp_path / "lane", tmp_path / "lane" / "p", ("~/.app/token",), real_home)


def test_a_symlinked_directory_in_the_lane_home_is_never_written_through(tmp_path, real_home):
    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / ".claude").symlink_to(real_home / ".claude")  # the lane's agent planted it
    before = (real_home / REL).stat().st_mode
    with pytest.raises(AU.AuthError, match="symlink"):
        AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    assert (real_home / REL).read_text() == LOGIN and (real_home / REL).stat().st_mode == before
    assert sorted(p.name for p in (real_home / ".claude").iterdir()) == [".credentials.json"]


def test_a_symlink_in_the_copys_place_is_replaced_not_followed(tmp_path, real_home):
    lane = tmp_path / "lane"
    (lane / ".claude").mkdir(parents=True)
    target = tmp_path / "victim"
    target.write_text("keep")
    target.chmod(0o644)
    (lane / REL).symlink_to(target)
    AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    assert not (lane / REL).is_symlink() and (lane / REL).read_text() == LOGIN
    assert target.read_text() == "keep" and (target.stat().st_mode & 0o777) == 0o644


def test_a_shrunk_list_leaves_no_stale_copy(tmp_path, real_home):
    (real_home / ".other").write_text("second")
    lane = tmp_path / "lane"
    AU.place(lane, lane / "p", ("~/" + REL, "~/.other"), real_home)
    AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    assert (lane / REL).exists() and not (lane / ".other").exists()


def test_a_failure_half_way_leaves_nothing_remove_cannot_find(tmp_path, real_home):
    lane = tmp_path / "lane"
    with pytest.raises(AU.AuthError):
        AU.place(lane, lane / "p", ("~/" + REL, "~/.missing"), real_home)
    assert (lane / REL).exists()
    AU.remove(lane, lane / "p")
    assert not (lane / REL).exists()


def test_remove_never_deletes_through_a_symlinked_directory(tmp_path, real_home):
    lane = tmp_path / "lane"
    AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    (lane / REL).chmod(0o600)
    (lane / REL).unlink()
    (lane / ".claude").rmdir()
    (lane / ".claude").symlink_to(real_home / ".claude")
    with pytest.raises(AU.AuthError, match="symlinked directory"):
        AU.remove(lane, lane / "p")
    assert (real_home / REL).read_text() == LOGIN


def test_no_home_in_the_env_port_refuses_never_guesses(
    tmp_path, tree, real_home, person, monkeypatch
):
    repo, _, _home = tree
    descriptor(repo)
    streams(repo)
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    monkeypatch.delenv("HOME")
    r = LN.launch(_request(tmp_path, tree, tpl(), rec, cfg_with()))
    assert isinstance(r, LN.Refused) and "HOME is not set" in " ".join(r.reasons)


def test_a_consent_without_a_file_list_still_refuses(tmp_path, tree, real_home, person):
    repo, _, _home = tree
    descriptor(repo)
    streams(repo)
    rec = Rec()
    AU.grant(rec, "claude", ("~/" + REL,))
    cfg = cfg_with()
    cfg.lanes.auth = {"claude-code": ["~/" + REL]}  # keyed under another name: no list for claude
    r = LN.launch(_request(tmp_path, tree, tpl(), rec, cfg))
    assert isinstance(r, LN.Refused) and "no files in [lanes].auth.claude" in " ".join(r.reasons)


def test_template_names_cannot_take_the_consent_prefixes(tree):
    repo, _, _ = tree
    descriptor(repo)
    for name in ("auth:claude", "revoke-auth:claude"):
        assert any("reserved" in p for p in T.problems(tpl(name=name), root=repo))


def test_an_empty_revoke_names_the_revoke_command(repo):
    from conftest import run_cli

    from ddflow.api import lane_views
    from ddflow.api._base import _load

    run_cli(repo, "init")
    log, cfg, st = _load(repo, "")
    got = lane_views.lane_template_approve(repo, "revoke-auth:", cfg, log, st)
    assert not got.ok and "revoke-auth:<harness>" in got.reason


# --- review round 2: the home itself, a directory in the copy's place, a corrupt manifest ------


def test_a_symlinked_lane_home_is_refused(tmp_path, real_home):
    (real_home / ".config").mkdir()
    lane = tmp_path / "lane"
    lane.symlink_to(real_home / ".config")  # the home itself points into the real home
    with pytest.raises(AU.AuthError, match="symlink"):
        AU.place(lane, tmp_path / "p", ("~/" + REL,), real_home)
    assert not (real_home / ".config" / ".claude").exists()


def test_a_lane_home_above_the_real_home_is_refused(tmp_path, real_home):
    with pytest.raises(AU.AuthError, match="real home or above"):
        AU.place(real_home.parent, tmp_path / "p", ("~/" + REL,), real_home)


def test_a_lane_home_inside_the_real_home_is_fine(real_home):
    lane = real_home / "src" / "proj" / ".ddflow" / "lane-home"  # a repo under the operator's home
    assert AU.place(lane, lane / "p", ("~/" + REL,), real_home) == (REL,)
    assert (real_home / REL).read_text() == LOGIN


def test_a_directory_in_the_copys_place_is_refused_cleanly(tmp_path, real_home):
    lane = tmp_path / "lane"
    (lane / REL).mkdir(parents=True)
    with pytest.raises(AU.AuthError, match="directory"):
        AU.place(lane, lane / "p", ("~/" + REL,), real_home)


def test_a_corrupt_manifest_is_refused_not_read_as_empty(tmp_path, real_home):
    lane = tmp_path / "lane"
    (lane / "p").mkdir(parents=True)
    (lane / "p" / AU.MANIFEST).write_text("{not json")
    with pytest.raises(AU.AuthError, match="cannot be read"):
        AU.place(lane, lane / "p", ("~/" + REL,), real_home)


# --- review round 3: every filesystem error is an AuthError; stale entries unlinked; manifest kept ---


def test_a_file_where_a_copy_directory_belongs_is_a_clean_refusal(tmp_path, real_home):
    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / ".claude").write_text("left by the agent")
    with pytest.raises(AU.AuthError, match="cannot be written"):
        AU.place(lane, lane / "p", ("~/" + REL,), real_home)


def test_a_stale_hard_link_is_unlinked_and_its_target_keeps_its_mode(tmp_path, real_home):
    lane = tmp_path / "lane"
    (lane / ".claude").mkdir(parents=True)
    other = tmp_path / "operator-file"
    other.write_text("x")
    other.chmod(0o640)
    (lane / REL).hardlink_to(other)
    AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    assert (other.stat().st_mode & 0o777) == 0o640 and other.read_text() == "x"
    assert (lane / REL).read_text() == LOGIN


def test_cleanup_keeps_the_manifest_when_the_copies_cannot_be_removed(tmp_path, real_home):
    lane = tmp_path / "lane"
    private = lane / PR.PRIVATE_DIR
    AU.place(lane, private, ("~/" + REL,), real_home)
    (private / AU.MANIFEST).write_text("{corrupt")
    out = PR.cleanup(lane)
    assert "not removed" in out and (private / AU.MANIFEST).exists()


# --- review round 4: the remaining filesystem errors; the same-file refusal back --------------


def test_a_file_where_the_private_dir_belongs_is_a_clean_refusal(tmp_path, real_home):
    lane = tmp_path / "lane"
    lane.mkdir()
    (lane / PR.PRIVATE_DIR).write_text("left by the agent")
    with pytest.raises(AU.AuthError, match="cannot be written"):
        AU.place(lane, lane / PR.PRIVATE_DIR, ("~/" + REL,), real_home)


def test_a_copy_that_cannot_be_removed_is_an_auth_error_and_cleanup_keeps_the_manifest(
    tmp_path, real_home, monkeypatch
):
    lane = tmp_path / "lane"
    private = lane / PR.PRIVATE_DIR
    AU.place(lane, private, ("~/" + REL,), real_home)
    import os

    real_unlink = os.unlink

    def refuse(path, *a, **kw):  # the unlink fails as EACCES would (root-safe, no mode bits)
        if Path(str(path)).name == ".credentials.json":
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(
        os, "unlink", refuse
    )  # copies are removed through fds (fsio_beneath.unlink_beneath)
    out = PR.cleanup(lane)
    assert "not removed" in out and (private / AU.MANIFEST).exists()


def test_the_copys_place_being_the_operators_own_file_is_refused(tmp_path, real_home):
    lane = tmp_path / "lane"
    (lane / ".claude").mkdir(parents=True)
    (lane / REL).hardlink_to(real_home / REL)  # by inode, the operator's own file
    with pytest.raises(AU.AuthError, match="operator's own file"):
        AU.place(lane, lane / "p", ("~/" + REL,), real_home)
    assert (real_home / REL).read_text() == LOGIN


def test_a_copy_under_a_symlinked_directory_stays_on_the_record(tmp_path, real_home):
    lane = tmp_path / "lane"
    private = lane / PR.PRIVATE_DIR
    AU.place(lane, private, ("~/" + REL,), real_home)
    (lane / ".claude").rename(lane / ".claude-moved")
    (lane / ".claude").symlink_to(lane / ".claude-moved")
    with pytest.raises(AU.AuthError, match="symlinked directory"):
        AU.remove(lane, private)
    assert REL in (private / AU.MANIFEST).read_text()


# --- standards (roborev, LAN Kimi): the private files' directory is confined too -----------------


def test_a_symlinked_private_dir_is_refused_and_nothing_lands_outside(tmp_path, real_home):
    lane = tmp_path / "lane"
    lane.mkdir()
    (real_home / ".somewhere").mkdir()
    (lane / PR.PRIVATE_DIR).symlink_to(real_home / ".somewhere")
    with pytest.raises(AU.AuthError, match="symlink"):
        AU.place(lane, lane / PR.PRIVATE_DIR, ("~/" + REL,), real_home)
    with pytest.raises(AU.AuthError, match="symlink"):
        AU.remove(lane, lane / PR.PRIVATE_DIR)
    assert list((real_home / ".somewhere").iterdir()) == []
    assert not (lane / REL).exists()


# --- critic round 5 (operator-approved): dangling manifest link, a directory in a copy's place,
# --- and a route template clearing an earlier launch's copies


def test_a_dangling_symlink_manifest_is_refused_not_read_as_no_copies(tmp_path, real_home):
    lane = tmp_path / "lane"
    private = lane / PR.PRIVATE_DIR
    AU.place(lane, private, ("~/" + REL,), real_home)
    (private / AU.MANIFEST).unlink()
    (private / AU.MANIFEST).symlink_to(tmp_path / "nonexistent")
    with pytest.raises(AU.AuthError, match="symlink"):
        AU.place(lane, private, ("~/" + REL,), real_home)


def test_a_directory_replacing_a_copy_stays_on_the_record(tmp_path, real_home):
    lane = tmp_path / "lane"
    private = lane / PR.PRIVATE_DIR
    AU.place(lane, private, ("~/" + REL,), real_home)
    (lane / REL).unlink()
    (lane / REL).mkdir()
    with pytest.raises(AU.AuthError, match="replaced by a directory"):
        AU.remove(lane, private)
    assert REL in (private / AU.MANIFEST).read_text()


def test_a_route_template_clears_an_earlier_launchs_copies(tmp_path, tree, real_home, person):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    AU.place(home, home / PR.PRIVATE_DIR, ("~/" + REL,), real_home)  # an earlier login launch
    assert (home / REL).exists()
    rec = Rec()
    t = tpl(route="lan-vllm", auth=AU.ROUTE, family="deepseek", price_in=1.0, price_out=2.0)
    r = LN.launch(_request(tmp_path, tree, t, rec, cfg_with()))
    assert isinstance(r, LN.Launched), r
    list(r.driver.events(r.handle, idle_s=5))
    r.driver.stop(r.handle)
    assert json.loads((tmp_path / "seen.json").read_text())["login"] is None
    assert not (home / REL).exists()
    r.release()
    PR.resolve("claude", repo).cleanup(home)
