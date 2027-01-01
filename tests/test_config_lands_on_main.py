"""An approved settings change goes onto main at once, as a commit of its own (B7b797e6873).

The operator decided it (Qffb91c0e9c): one approval, one landed change. Every case here is about what
must hold for that: the operator's own answer, one key, one value, one place, nothing else in the
commit, and nothing lost when it does not work out."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git
from test_approvals_mcp import person_approves

from ddflow.api.setup import config as A
from ddflow.api.setup import config_landing as CL
from ddflow.core import outcome as O
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services import configcommit as CC
from ddflow.services.approvals import config_record as CR

LANE = "lane-a"
KEY, VALUE = "review.max_rounds", "7"
GLOB = '["docs/log/**"]'


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo: Path) -> Path:
    """A project whose settings are on main."""
    installed_project(repo)
    assert _out(repo, "ls-files", CC.SETTINGS) == CC.SETTINGS
    return repo


def _set(repo: Path, approval: str = "", *, key=KEY, value=VALUE, agent=LANE, **kw) -> O.Outcome:
    edit = A.ConfigEdit(set=key, value=value, value_set=True, **kw)
    return A.configure(repo, edit, agent=agent, approval=approval, where=repo)


def _rows(repo: Path) -> dict[str, dict]:
    return asks_of(fold(EventLog(repo, "x").read_all(), strict=False))


def _request(repo: Path, **kw) -> str:
    before = set(_rows(repo))
    out = _set(repo, "request", **kw)
    assert out.exit == O.REFUSED, out.reason
    (new,) = set(_rows(repo)) - before
    return new


def _asked(repo: Path, **kw) -> str:
    ask = _request(repo, **kw)
    assert person_approves(repo, ask)[0] == 0
    return ask


def _out(repo: Path, *args: str) -> str:
    return git(repo, *args).strip()


def _head(repo: Path) -> str:
    return _out(repo, "rev-parse", "HEAD")


def _value(repo: Path, key: str = KEY):
    section, _, name = key.partition(".")
    text = (repo / CC.SETTINGS).read_text()
    return tomllib.loads(text).get(section, {}).get(name)


def _unused(repo: Path, ask: str) -> bool:
    return _rows(repo)[ask]["used"] == 0


def _settings_commits(repo: Path) -> list[str]:
    return _out(repo, "log", "--format=%H", "--", CC.SETTINGS, CC.ATTRIBUTES).splitlines()


# -- one approval, one landed change --------------------------------------------


def test_an_approved_setting_is_one_commit_on_main(proj):
    (proj / "mine.txt").write_text("staged by somebody\n")
    git(proj, "add", "mine.txt")
    (proj / "README.md").write_text("changed by somebody\n")
    ask = _asked(proj)
    start = len(_settings_commits(proj))
    out = _set(proj, ask)
    assert out.exit == O.OK, out.reason
    made = _settings_commits(proj)
    assert len(made) == start + 1 and out.data["committed"] == made[0]
    assert _out(proj, "show", "--name-only", "--format=", made[0]) == CC.SETTINGS
    assert ask in _out(proj, "log", "-1", "--format=%s", made[0])
    assert f"{KEY} = {VALUE}" in _out(proj, "log", "-1", "--format=%s", made[0])
    added = [x for x in _out(proj, "show", "--format=", made[0]).splitlines() if x[:1] == "+"]
    assert [x for x in added if not x.startswith("+++")][-1].replace(" ", "") == "+max_rounds=7"
    status = _out(proj, "status", "--porcelain", "--", CC.SETTINGS, "mine.txt", "README.md")
    assert "mine.txt" in status and "README.md" in status and CC.SETTINGS not in status
    assert _value(proj) == 7 and not _unused(proj, ask)


def test_the_request_says_where_it_goes_and_what_it_changes(proj):
    ask = _request(proj)
    text = _rows(proj)[ask]["text"]
    assert "committed to main at once, as a commit of its own" in text
    assert "no item, no review, no test run" in text and "committed_to=main" in text
    assert "-> 7" in text and "not set (the default holds)" in text
    assert ".gitattributes" not in text


def test_it_is_used_once(proj):
    ask = _asked(proj)
    assert _set(proj, ask).exit == O.OK
    assert A.configure(proj, A.ConfigEdit(set=KEY, value="4", value_set=True), where=proj)
    git(proj, "commit", "-qam", "the operator took it back")
    assert _set(proj, ask).exit == O.REFUSED and _value(proj) == 4


# -- only what was approved ------------------------------------------------------


@pytest.mark.parametrize(
    "other",
    [
        {"value": "0"},
        {"key": "review.degraded_cooldown_s"},
        {"agent": "lane-b"},
        {"local": True},
    ],
)
def test_another_value_key_lane_or_layer_is_not_covered(proj, other):
    ask, head = _asked(proj), _head(proj)
    out = _set(proj, ask, **other)
    assert out.exit == O.REFUSED, out.reason
    assert _head(proj) == head and _unused(proj, ask) and _value(proj) is None


@pytest.mark.parametrize("state", ["pending", "denied"])
def test_without_the_operators_yes_nothing_is_written(proj, state):
    ask = _request(proj)
    if state == "denied":
        row = _rows(proj)[ask]
        assert run_cli(proj, "approvals", "deny", ask, "--digest", row["digest"][:12])[0] == 0
    head = _head(proj)
    assert _set(proj, ask).exit == O.REFUSED
    assert _head(proj) == head and _value(proj) is None


def test_no_standing_rule_puts_a_setting_onto_main(proj):
    ask, head = _request(proj), _head(proj)
    row = _rows(proj)[ask]
    data = {"id": ask, "outcome": "approved", "digest": row["digest"], "by": "policy:x"}
    data |= {
        "via": "policy",
        "policy": True,
        "level": 1,
        "human": False,
        "source": "policy",
    }
    EventLog(proj, LANE).append("ask.answered", ask, data)
    out = _set(proj, ask)
    assert out.exit == O.REFUSED and "standing rule" in out.reason
    assert _head(proj) == head and _value(proj) is None
    assert CL.not_the_operators({"id": "Q", "policy": False, "via": "harness"}) == ""


def test_an_approval_that_did_not_say_it_covers_no_commit(proj, monkeypatch):
    """One given before this existed, or for a file that was not on main yet."""
    with monkeypatch.context() as then:
        then.setattr(CC, "applies", lambda *_a: False)
        ask = _asked(proj)
    assert "committed_to" not in _rows(proj)[ask]["text"]
    head = _head(proj)
    assert _set(proj, ask).exit == O.REFUSED
    assert _head(proj) == head and _unused(proj, ask) and _value(proj) is None


# -- nothing else goes with it ----------------------------------------------------


def _edited(repo: Path, rel: str) -> None:
    at = repo / rel
    at.write_text((at.read_text() if at.exists() else "") + "\n# by hand\n")


def _staged(repo: Path, rel: str) -> None:
    was = (repo / rel).read_bytes() if (repo / rel).exists() else None
    _edited(repo, rel)
    git(repo, "add", rel)
    (repo / rel).unlink() if was is None else (repo / rel).write_bytes(was)


def _hidden(repo: Path, rel: str) -> None:
    """Changed, and git was told not to look."""
    git(repo, "update-index", "--skip-worktree", rel)
    _edited(repo, rel)


def _executable(repo: Path, rel: str) -> None:
    """The same content, and git still calls the file changed."""
    git(repo, "config", "core.fileMode", "true")
    (repo / rel).chmod(0o755)


@pytest.mark.parametrize("when", ["before the request", "after the answer"])
@pytest.mark.parametrize("rel", [CC.SETTINGS, CC.ATTRIBUTES])
@pytest.mark.parametrize("how", [_edited, _staged, _hidden, _executable])
def test_another_uncommitted_change_in_either_file_stops_it(proj, when, rel, how):
    if not _out(proj, "ls-files", rel):
        (proj / rel).write_text("*.png binary\n")
        git(proj, "add", rel)
        git(proj, "commit", "-qm", "attributes")
    ask = _asked(proj) if when == "after the answer" else ""
    how(proj, rel)
    head, text = _head(proj), (proj / rel).read_bytes()
    asked = len(_rows(proj))
    out = _set(proj, ask or "request")
    assert out.exit == O.REFUSED and rel in out.reason, out.reason
    assert len(_rows(proj)) == asked, "the operator is not asked for what cannot land"
    assert _head(proj) == head and (proj / rel).read_bytes() == text and _value(proj) is None
    assert not ask or _unused(proj, ask)


def _on_a_branch(repo: Path) -> None:
    git(repo, "switch", "-qc", "side")


def _in_a_merge(repo: Path) -> None:
    (repo / ".git" / "MERGE_HEAD").write_text(_head(repo) + "\n")


@pytest.mark.parametrize(
    "state, said",
    [(_on_a_branch, "default branch"), (_in_a_merge, "merge is in progress")],
)
def test_a_checkout_that_is_not_ready_is_refused_and_named(proj, state, said):
    ask = _asked(proj)
    state(proj)
    out = _set(proj, ask)
    assert out.exit == O.REFUSED and said in out.reason
    assert _unused(proj, ask) and _value(proj) is None


# -- the lines .gitattributes gets ------------------------------------------------


def test_the_request_names_the_attribute_lines_and_they_land_with_it(proj):
    ask = _request(proj, key="lease.append_only_globs", value=GLOB)
    text = _rows(proj)[ask]["text"]
    assert "also in that commit: .gitattributes gets `docs/log/** merge=union`" in text
    assert "gitattributes=" in text
    assert person_approves(proj, ask)[0] == 0
    out = _set(proj, ask, key="lease.append_only_globs", value=GLOB)
    assert out.exit == O.OK, out.reason
    names = _out(proj, "show", "--name-only", "--format=", out.data["committed"]).split()
    assert sorted(names) == sorted([CC.SETTINGS, CC.ATTRIBUTES])
    assert "docs/log/** merge=union" in _out(proj, "show", f"HEAD:{CC.ATTRIBUTES}")


def test_other_attribute_lines_than_the_request_showed_need_a_new_answer(proj):
    ask = _asked(proj, key="lease.append_only_globs", value=GLOB)
    (proj / CC.ATTRIBUTES).write_text("docs/log/** merge=union\n")  # main has the line by now
    git(proj, "add", CC.ATTRIBUTES)
    git(proj, "commit", "-qm", "the line")
    head = _head(proj)
    assert _set(proj, ask, key="lease.append_only_globs", value=GLOB).exit == O.REFUSED
    assert _head(proj) == head and _unused(proj, ask)


def test_lines_that_differ_in_the_write_itself_are_taken_back(proj, monkeypatch):
    ask, head = _asked(proj), _head(proj)
    real = CC.before(proj)

    def more(home: Path) -> list[str]:
        (home / CC.ATTRIBUTES).write_text("x merge=union\n")
        return ["x merge=union"] if home == proj else []

    monkeypatch.setattr(CC.SF, "sync_attributes", more)
    out = _set(proj, ask)
    assert out.exit == O.REFUSED and "other lines than the request showed" in out.reason
    assert CC.before(proj) == real and _head(proj) == head and _unused(proj, ask)


# -- when it does not work out ------------------------------------------------------


def _git_refuses(mp) -> None:
    mp.setattr(CC.EC, "_commit_on_head", lambda *_a: ("", "git could not write the tree"))


def _git_dies(mp) -> None:
    def dead(*_a):
        raise OSError("No space left on device")

    mp.setattr(CC.EC, "_commit_on_head", dead)


@pytest.mark.parametrize("fails", [_git_refuses, _git_dies])
def test_a_commit_that_fails_leaves_no_trace_and_the_approval_unused(proj, monkeypatch, fails):
    ask, head, was = _asked(proj), _head(proj), CC.before(proj)
    with monkeypatch.context() as broken:
        fails(broken)
        if fails is _git_dies:
            with pytest.raises(OSError, match="No space"):
                _set(proj, ask)
        else:
            out = _set(proj, ask)
            assert out.exit == O.REFUSED and "could not write the tree" in out.reason
            assert f"{ask} is unused" in out.reason
    assert CC.before(proj) == was and _head(proj) == head and _unused(proj, ask)
    assert not CR.drift(proj), "and no setting counts as changed outside ddflow"
    assert _set(proj, ask).exit == O.OK and _value(proj) == 7


def test_a_commit_git_made_without_saying_so_counts(proj, monkeypatch):
    real = CC.EC._commit_on_head

    def silent(*a):
        real(*a)
        return "", "git did not say whether it was made"

    monkeypatch.setattr(CC.EC, "_commit_on_head", silent)
    ask = _asked(proj)
    out = _set(proj, ask)
    assert out.exit == O.OK and out.data["committed"] == _head(proj) and not _unused(proj, ask)


def test_a_commit_that_lands_in_between_is_kept(proj, monkeypatch):
    ask = _asked(proj)
    real = CC.EC._private_index
    done = []

    def meanwhile(*a, **kw):
        built = real(*a, **kw)
        if not done:
            done.append(1)
            (proj / "other.txt").write_text("theirs\n")
            git(proj, "add", "other.txt")
            git(proj, "commit", "-qm", "theirs")
        return built

    monkeypatch.setattr(CC.EC, "_private_index", meanwhile)
    assert _set(proj, ask).exit == O.OK
    assert _out(proj, "show", "HEAD:other.txt") == "theirs"
    assert "max_rounds = 7" in _out(proj, "show", f"HEAD:{CC.SETTINGS}")


def test_a_settings_change_that_lands_in_between_is_not_laid_over(proj, monkeypatch):
    ask = _asked(proj)
    real = CC.EC._commit_on_head

    def meanwhile(repo, taken, index, message, read_at):
        mine = (proj / CC.SETTINGS).read_bytes()
        (proj / CC.SETTINGS).write_bytes(mine + b"\n# theirs\n")
        git(proj, "add", CC.SETTINGS)
        git(proj, "commit", "-qm", "theirs")
        (proj / CC.SETTINGS).write_bytes(mine)
        return real(repo, taken, index, message, read_at)

    monkeypatch.setattr(CC.EC, "_commit_on_head", meanwhile)
    out = _set(proj, ask)
    assert out.exit == O.REFUSED and _unused(proj, ask)
    assert "# theirs" in _out(proj, "show", f"HEAD:{CC.SETTINGS}")


def test_settings_put_back_are_recorded_so_although_the_other_file_is_not(proj, monkeypatch):
    real = CC.put_back

    def only_the_settings(repo, was, wrote):
        assert real(repo, was, wrote) == ""
        return f"{CC.ATTRIBUTES} could not be put back"

    ask = _asked(proj)
    _git_refuses(monkeypatch)
    monkeypatch.setattr(CC, "put_back", only_the_settings)
    assert _set(proj, ask).exit == O.REFUSED and _value(proj) is None
    assert not CR.drift(proj), "the value put back does not count as changed outside ddflow"


def test_what_could_not_be_taken_back_is_not_called_unwritten(proj, monkeypatch):
    ask, head = _asked(proj), _head(proj)
    _git_refuses(monkeypatch)
    monkeypatch.setattr(CC, "put_back", lambda *_a: f"{CC.SETTINGS} could not be put back")
    out = _set(proj, ask)
    assert out.exit == O.REFUSED and _head(proj) == head and _unused(proj, ask)
    assert _value(proj) == 7 and "could not be put back" in out.reason
    assert "Nothing was written" not in out.reason


def test_a_change_by_another_hand_in_the_same_moment_is_neither_lost_nor_landed(proj, monkeypatch):
    ask, head = _asked(proj), _head(proj)
    real = A.CW.apply_edit

    def saved_meanwhile(*a, **kw):
        if not kw.get("dry_run"):
            _edited(proj, CC.SETTINGS)
        return real(*a, **kw)

    monkeypatch.setattr(A.CW, "apply_edit", saved_meanwhile)
    out = _set(proj, ask)
    assert out.exit == O.FAIL and "another hand" in out.reason
    text = (proj / CC.SETTINGS).read_text()
    assert "# by hand" in text and _value(proj) == 7 and _head(proj) == head


# -- where it stays as it was --------------------------------------------------------


def _pull_requests(repo: Path) -> None:
    path = repo / CC.SETTINGS
    path.write_text(path.read_text() + '\n[flow]\nintegration = "pr"\n')
    git(repo, "commit", "-qam", "pull requests")


def _not_in_git(repo: Path) -> None:
    git(repo, "rm", "-q", "--cached", CC.SETTINGS)
    git(repo, "commit", "-qm", "not ours to track")


@pytest.mark.parametrize("how", [_pull_requests, _not_in_git])
def test_where_ddflow_does_not_land_on_main_it_is_written_as_before(proj, how):
    how(proj)
    ask, head = _asked(proj), _head(proj)
    assert "committed_to" not in _rows(proj)[ask]["text"]
    out = _set(proj, ask)
    assert out.exit == O.OK and "committed" not in out.data
    assert _head(proj) == head and _value(proj) == 7


def test_this_machines_setting_is_never_committed(proj):
    ask, head = _asked(proj, local=True), _head(proj)
    assert _set(proj, ask, local=True).exit == O.OK and _head(proj) == head


def test_a_persons_own_edit_is_written_and_not_committed(proj):
    head = _head(proj)
    edit = A.ConfigEdit(set=KEY, value=VALUE, value_set=True)
    assert A.configure(proj, edit, where=proj).exit == O.OK
    assert _head(proj) == head and _value(proj) == 7


def test_a_setting_that_says_it_already_is_not_asked_for(proj):
    assert _set(proj, _asked(proj)).exit == O.OK
    asked = len(_rows(proj))
    out = _set(proj, "request")
    assert out.exit == O.REFUSED and "already" in out.reason and len(_rows(proj)) == asked


def test_the_command_line_says_it_was_committed(proj):
    ask = _asked(proj)
    code, out, err = run_cli(proj, "config", KEY, VALUE, "--approval", ask, agent=LANE)
    assert code == 0, out + err
    assert f"committed to main as {_head(proj)[:12]}" in out
