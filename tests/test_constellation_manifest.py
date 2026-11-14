"""CN-manifest: the constellation manifest -- member projects with name, remote, role and trust.

A committed file (`.ddflow/constellation.toml`) and a record kind declared as data; one command
(`ddflow constellation`, an action of the `ddflow_admin` family over MCP) adds, edits and removes
members, every change an event, and `sync` makes the log and the file agree."""

from __future__ import annotations

import json
import tomllib

import pytest
from conftest import run_cli

import ddflow.api.constellation as CN
import ddflow.api.constellation_sync as CNS
import ddflow.api.records as R
import ddflow.core.constellation as CC
import ddflow.core.outcome as O
from ddflow.config import Config
from ddflow.config._errors import InvalidValue
from ddflow.surfaces.mcp import Server

FILE = ".ddflow/constellation.toml"


def _file(repo):
    return tomllib.loads((repo / FILE).read_text(encoding="utf-8")).get("member", [])


def _add(repo, name="tests", **kw):
    kw = {"remote": "git@example.com:org/tests.git", "role": "consumer", **kw}
    return CN.member_add(repo, name=name, agent="a", **kw)


def test_the_kind_is_declared_as_data_and_matches_the_core_vocabulary():
    kind = R.KINDS["constellation_member"]
    assert not kind.surfaced and kind.search and kind.recall and kind.resource
    assert kind.field("role").choices == CC.ROLES == ("provider", "consumer", "both", "spec-only")
    assert kind.field("trust").choices == CC.TRUSTS == ("own", "org", "external")
    from ddflow.config_sections import constellation as knobs

    assert knobs.NAME.pattern == CC.NAME.pattern and knobs.TRUSTS == CC.TRUSTS


def test_an_add_writes_the_file_and_records_one_event(repo):
    out = _add(repo)
    assert out.exit == O.OK, out.reason
    assert _file(repo) == [
        {
            "constellation": "default",
            "name": "tests",
            "remote": "git@example.com:org/tests.git",
            "role": "consumer",
            "trust": "external",  # safe by default: the least trusted until said otherwise
        }
    ]
    shown = R.record_show(repo, R.KINDS["constellation_member"], "default.tests", agent="a").data
    assert shown["fields"]["role"] == "consumer"
    assert [h["event"] for h in shown["history"]] == ["def.recorded"]


def test_a_project_may_belong_to_several_constellations(repo):
    assert _add(repo, constellation="acme").exit == O.OK
    assert _add(repo, constellation="partners", trust="org").exit == O.OK
    got = {(m["constellation"], m["name"], m["trust"]) for m in _file(repo)}
    assert got == {("acme", "tests", "external"), ("partners", "tests", "org")}
    rows = CN.member_list(repo, constellation="partners", agent="a").data["rows"]
    assert [(r["constellation"], r["name"]) for r in rows] == [("partners", "tests")]


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"role": "boss"}, "role must be one of"),
        ({"trust": "friend"}, "trust must be one of"),
        ({"name": "bad name"}, "name"),
        ({"constellation": "x y"}, "constellation"),
        ({"remote": ""}, "remote"),
        ({"remote": "https://bob:hunter2@example.com/x.git"}, "credential"),
    ],
)
def test_a_bad_member_is_refused_and_writes_nothing(repo, kw, why):
    out = _add(repo, **kw)
    assert out.exit != O.OK and why in out.reason
    assert not (repo / FILE).exists()


def test_a_duplicate_member_is_refused(repo):
    _add(repo)
    out = _add(repo, remote="git@example.com:other/tests.git")
    assert out.exit == O.REFUSED and "already" in out.reason


def test_edit_changes_named_fields_and_keeps_the_history(repo):
    _add(repo)
    out = CN.member_edit(repo, name="tests", trust="own", role="both", agent="a")
    assert out.exit == O.OK, out.reason
    assert _file(repo)[0]["trust"] == "own" and _file(repo)[0]["role"] == "both"
    hist = CN.member_history(repo, name="tests", agent="a").data["entries"]
    assert [h["event"] for h in hist] == ["def.recorded", "def.updated"]
    assert CN.member_edit(repo, name="ghost", trust="own", agent="a").exit != O.OK
    assert CN.member_edit(repo, name="tests", agent="a").exit == O.NOTHING


def test_remove_needs_a_reason_and_retires_the_record_with_its_history(repo):
    _add(repo)
    assert CN.member_remove(repo, name="tests", reason="", agent="a").exit != O.OK
    assert _file(repo)
    out = CN.member_remove(repo, name="tests", reason="repo archived", agent="a")
    assert out.exit == O.OK, out.reason
    assert _file(repo) == []
    hist = CN.member_history(repo, name="tests", agent="a").data["entries"]
    assert [h["event"] for h in hist] == ["def.recorded", "def.retired"]
    assert _add(repo).exit == O.OK  # added again after a removal


def test_a_member_whose_remote_the_log_masked_is_not_restored_from_it(repo):
    # the log's network pass masks a private host name; the file keeps the truth
    _add(repo, remote="git@nas.home.arpa:org/tests.git")
    (repo / FILE).unlink()
    out = CNS.member_sync(repo, agent="a")
    assert out.exit == O.NOTHING and out.data["unrestorable"] == ["default.tests"]
    assert not (repo / FILE).exists()


@pytest.mark.parametrize("name", ["lan", "local", "internal"])
def test_a_name_the_log_would_mask_as_a_host_is_reserved(repo, name):
    out = _add(repo, name=name)
    assert out.exit != O.OK and "reserved" in out.reason


def test_sync_records_a_hand_edit_and_restores_a_missing_file(repo):
    _add(repo, remote="https://example.com/org/tests.git")
    text = (repo / FILE).read_text(encoding="utf-8")
    (repo / FILE).write_text(
        text.replace('"consumer"', '"provider"')
        + '\n[[member]]\nname = "specs"\nremote = "https://example.com/org/specs.git"\n'
        'role = "spec-only"\ntrust = "org"\n',
        encoding="utf-8",
    )
    out = CNS.member_sync(repo, agent="a")
    assert out.exit == O.OK, out.reason
    assert out.data["recorded"] == ["default.specs"] and out.data["updated"] == ["default.tests"]
    assert CNS.member_sync(repo, agent="a").exit == O.NOTHING  # nothing left to say
    (repo / FILE).unlink()
    out = CNS.member_sync(repo, agent="a")
    assert out.exit == O.OK and sorted(out.data["restored"]) == ["default.specs", "default.tests"]
    assert {m["name"] for m in _file(repo)} == {"specs", "tests"}


def test_a_file_that_does_not_parse_is_never_overwritten(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / FILE).write_text("[[member]\nbroken", encoding="utf-8")
    out = _add(repo)
    assert out.exit != O.OK and "constellation.toml" in out.reason
    assert (repo / FILE).read_text(encoding="utf-8") == "[[member]\nbroken"


def test_the_leading_comments_of_the_file_survive_a_write(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / FILE).write_text("# my constellation notes\n\n", encoding="utf-8")
    _add(repo)
    assert (repo / FILE).read_text(encoding="utf-8").startswith("# my constellation notes")


def test_the_member_cap_is_a_knob(repo):
    cfg_dir = repo / ".ddflow"
    cfg_dir.mkdir(exist_ok=True)
    (cfg_dir / "config.toml").write_text("[constellation]\nmax_members = 1\n", encoding="utf-8")
    assert _add(repo).exit == O.OK
    out = _add(repo, name="more")
    assert out.exit == O.REFUSED and "max_members" in out.reason


def test_the_knobs_exist_with_safe_defaults():
    c = Config().constellation
    assert (c.manifest, c.default_name, c.default_trust) == (
        ".ddflow/constellation.toml",
        "default",
        "external",
    )
    assert c.max_members > 0


def test_the_manifest_path_stays_inside_the_project(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[constellation]\nmanifest = "../elsewhere.toml"\n', encoding="utf-8"
    )
    with pytest.raises(InvalidValue, match="inside the project"):
        _add(repo)
    assert not (repo.parent / "elsewhere.toml").exists()


def test_the_cli_adds_lists_edits_and_removes(repo):
    code, _, err = run_cli(
        repo, "constellation", "add", "tests", "--remote", "git@example.com:o/t.git",
        "--role", "consumer", agent="a",
    )  # fmt: skip
    assert code == 0, err
    code, out, _ = run_cli(repo, "constellation", "list", agent="a")
    assert code == 0 and "tests" in out and "consumer" in out and "external" in out
    assert run_cli(repo, "constellation", "edit", "tests", "--trust", "own", agent="a")[0] == 0
    code, out, _ = run_cli(repo, "constellation", "history", "tests", agent="a")
    assert code == 0 and "def.updated" in out
    assert run_cli(repo, "constellation", "remove", "tests", agent="a")[0] != 0  # a reason is due
    code, _, err = run_cli(
        repo, "constellation", "remove", "tests", "--reason", "gone", agent="a"
    )  # fmt: skip
    assert code == 0, err
    assert _file(repo) == []


def test_over_mcp_it_is_an_action_of_an_existing_family(repo):
    from ddflow.surfaces.tools import families as F

    assert tuple(F.placement("ddflow_constellation")) == ("ddflow_admin", "constellation")

    def call(**args):
        reply = Server(repo).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ddflow_admin",
                    "arguments": {"action": "constellation", **args},
                },
            }
        )
        return reply["result"]

    res = call(verb="add", name="tests", remote="git@example.com:o/t.git", role="provider")
    assert not res.get("isError"), res
    body = json.loads(call(verb="list")["content"][0]["text"])
    assert [r["name"] for r in body["rows"]] == ["tests"]


def test_the_generic_record_surface_reads_members_and_search_finds_them(repo):
    _add(repo)
    code, out, _ = run_cli(
        repo, "record", "constellation_member", "list", agent="a"
    )  # fmt: skip
    assert code == 0 and "tests" in out


def test_search_finds_a_member_by_its_remote_text(repo):
    _add(repo, notes="owner alice", remote="https://example.com/org/billing.git")
    code, out, _ = run_cli(
        repo, "record", "constellation_member", "search", "--query", "alice", agent="a"
    )
    assert code == 0 and "default.tests" in out


@pytest.mark.parametrize(
    "remote",
    ["https://bob:hunter2@example.com/x.git", "https://bob:hunter2\n@example.com/x.git", "a b"],
)
def test_a_remote_with_a_credential_or_whitespace_never_reaches_the_file(repo, remote):
    out = _add(repo, remote=remote)
    assert out.exit != O.OK and not (repo / FILE).exists()


def test_a_member_in_the_file_only_is_removed_with_an_event(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / FILE).write_text(
        '[[member]]\nname = "ghost"\nremote = "https://example.com/g.git"\nrole = "both"\n',
        encoding="utf-8",
    )
    assert CN.member_remove(repo, name="ghost", reason="cleanup", agent="a").exit == O.OK
    assert _file(repo) == []
    hist = CN.member_history(repo, name="ghost", agent="a").data["entries"]
    assert [h["event"] for h in hist] == ["def.recorded", "def.retired"]


def test_sync_does_not_say_agree_while_a_conflict_stands(repo):
    _add(repo, remote="https://example.com/org/tests.git")
    CN.R.record_remove(repo, CN._kind(), "default.tests", reason="x", agent="a")
    out = CNS.member_sync(repo, agent="a")
    assert out.exit == O.NOTHING and out.data["conflicts"] == ["default.tests"]
    assert "agree" not in out.reason


def test_a_backslash_manifest_path_is_refused():
    with pytest.raises(InvalidValue):
        Config.check({"constellation": {"manifest": "\\\\server\\share\\c.toml"}})


@pytest.mark.parametrize(
    "remote",
    ["https://ghp_abcdef123456@github.com/org/r.git", "HTTPS://tok@example.com/r.git"],
)
def test_a_token_in_an_http_remote_is_a_credential(repo, remote):
    out = _add(repo, remote=remote)
    assert out.exit != O.OK and "credential" in out.reason
    secret = remote.split("//")[1].split("@")[0]
    assert secret not in out.reason and not (repo / FILE).exists()
    assert (
        _add(repo, remote="ssh://git@example.com/org/r.git").exit == O.OK
    )  # a login, not a secret


def test_the_default_name_knob_cannot_name_what_a_member_cannot(repo):
    with pytest.raises(InvalidValue):
        Config.check({"constellation": {"default_name": "-foo"}})


def test_the_sync_text_says_what_it_left_alone(repo):
    _add(repo, remote="git@nas.home.arpa:org/tests.git")  # a private host the log masks
    (repo / FILE).unlink()
    _code, out, _ = run_cli(repo, "constellation", "sync", agent="a")
    assert "unrestorable" in out and "add" in out


def test_an_at_sign_in_a_query_is_not_userinfo(repo):
    assert _add(repo, remote="https://example.com/r.git?ref=a@b").exit == O.OK
    assert _add(repo, name="two", remote="https://example.com?x@y").exit == O.OK
