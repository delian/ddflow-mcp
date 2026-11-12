"""One identity per lease (GR-identity): a declared alias maps a second name onto the lease's holder.

The operator's decision is MAP, under hard limits: the alias is declared explicitly by the
lease holder or the operator (never inferred), maps only onto that lease's own holder, dies
with the lease, and never touches what makes a call an agent's, so no person-only act opens
to an alias. Each limit has a hostile test here."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import lifecycle as LC
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import identity as ID
from ddflow.services import identity_alias as AL


def _seed(repo: Path, *items: str) -> None:
    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    for i in items:
        log.append("task.added", i, {"parent": "P1", "title": i, "globs": [f"{i.lower()}/*"]})


def _claim(repo: Path, item: str, agent: str) -> None:
    out = LC.claim(repo, item, agent=agent, no_worktree=True)
    assert out.exit == 0, out.reason


def _who(repo: Path, name: str) -> ID.AgentId:
    return ID.resolve(repo, Config.load(repo), name)


def _declare(repo: Path, item: str, alias: str, by: str, operator: bool = False):
    return AL.declare(repo, item, alias, by=by, operator=operator)


@pytest.fixture
def two_lanes(repo):
    _seed(repo, "T1", "T2")
    _claim(repo, "T1", "lane-a")
    _claim(repo, "T2", "lane-b")
    return repo


def test_without_an_alias_a_second_name_is_just_itself(two_lanes):
    assert _who(two_lanes, "shell-a") == ID.AgentId("shell-a", "explicit")


def test_the_holder_declares_an_alias_and_both_names_are_one_holder(two_lanes):
    ok, msg = _declare(two_lanes, "T1", "shell-a", by="lane-a")
    assert ok, msg
    assert _who(two_lanes, "shell-a") == ID.AgentId("lane-a", "alias")
    assert _who(two_lanes, "lane-a") == ID.AgentId("lane-a", "explicit")


def test_the_operator_may_declare_for_any_lease(two_lanes):
    ok, msg = _declare(two_lanes, "T2", "shell-b", by="", operator=True)
    assert ok, msg
    assert _who(two_lanes, "shell-b").id == "lane-b"


def test_a_non_holder_cannot_declare_an_alias_of_someone_elses_lease(two_lanes):
    ok, msg = _declare(two_lanes, "T2", "shell-x", by="lane-a")
    assert not ok and "holder" in msg
    assert _who(two_lanes, "shell-x").id == "shell-x"


def test_an_alias_cannot_be_another_lanes_name(two_lanes):
    ok, msg = _declare(two_lanes, "T1", "lane-b", by="lane-a")
    assert not ok and "lane-b" in msg
    assert _who(two_lanes, "lane-b").id == "lane-b"  # still itself, never lane-a


def test_an_alias_cannot_be_the_holders_own_or_an_invalid_name(two_lanes):
    assert not _declare(two_lanes, "T1", "lane-a", by="lane-a")[0]
    assert not _declare(two_lanes, "T1", " bad name ", by="lane-a")[0]
    assert not _declare(two_lanes, "T1", "", by="lane-a")[0]


def test_an_alias_already_bound_to_another_lane_is_refused(two_lanes):
    assert _declare(two_lanes, "T1", "shell", by="lane-a")[0]
    ok, msg = _declare(two_lanes, "T2", "shell", by="lane-b")
    assert not ok and "already" in msg
    assert _who(two_lanes, "shell").id == "lane-a"


def test_a_perfect_forgery_of_the_index_file_maps_nothing(two_lanes):
    """An attacker copies what a legitimate declaration leaves, for lane-b's lease, with the
    right holder and the current lease event: without the holder's note in the log, nothing."""
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    st = fold(EventLog(two_lanes, "r").read_all())
    (d / "evil.json").write_text(
        json.dumps({"item": "T2", "holder": "lane-b", "event": st.items["T2"].lease.event})
    )
    assert _who(two_lanes, "evil").id == "evil"


def test_a_copy_or_symlink_of_a_real_alias_file_does_not_inherit_it(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    d = AL.alias_dir(two_lanes)
    (d / "evil.json").write_text((d / "shell-a.json").read_text())
    (d / "evil2.json").symlink_to(d / "shell-a.json")
    assert _who(two_lanes, "evil").id == "evil" and _who(two_lanes, "evil2").id == "evil2"


def test_a_note_not_authored_by_the_holder_maps_nothing(two_lanes):
    """lane-a writes the note for lane-b's lease: the log does not stand behind it."""
    st = fold(EventLog(two_lanes, "r").read_all())
    EventLog(two_lanes, "lane-a").append(
        "session.note",
        "T2",
        {
            "item": "T2",
            "source": AL.SOURCE,
            "alias": "evil",
            "lease_event": st.items["T2"].lease.event,
            "text": "forged",
        },
    )
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "evil.json").write_text("{}")
    assert _who(two_lanes, "evil").id == "evil"


def test_a_note_for_a_previous_lease_of_the_item_maps_nothing(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    LC.release(two_lanes, "T1", agent="lane-a")
    _claim(two_lanes, "T1", "lane-a")  # the same holder, a NEW lease
    assert _who(two_lanes, "shell-a").id == "shell-a"


def test_a_malformed_index_entry_or_note_never_crashes_resolution(two_lanes):
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "bad.json").write_text('{"item": [], "holder": "H"}')
    EventLog(two_lanes, "lane-a").append(
        "session.note", "T1", {"source": AL.SOURCE, "alias": "bad", "item": ["x"], "text": "t"}
    )
    assert _who(two_lanes, "bad").id == "bad"


def test_garbage_in_the_alias_directory_is_ignored(two_lanes):
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "x.json").write_text("{not json")
    (d / "y.json").write_text("[1, 2]")
    assert _who(two_lanes, "x").id == "x" and _who(two_lanes, "y").id == "y"


def test_the_alias_dies_with_the_release(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    assert _who(two_lanes, "shell-a").id == "lane-a"
    out = LC.release(two_lanes, "T1", agent="lane-a")
    assert out.exit == 0, out.reason
    assert _who(two_lanes, "shell-a").id == "shell-a"


def test_a_new_lease_on_the_item_does_not_inherit_the_alias(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    LC.release(two_lanes, "T1", agent="lane-a")
    _claim(two_lanes, "T1", "lane-c")
    assert _who(two_lanes, "shell-a").id == "shell-a"  # never lane-c either


def test_a_declaration_on_a_released_item_is_refused(two_lanes):
    LC.release(two_lanes, "T1", agent="lane-a")
    ok, msg = _declare(two_lanes, "T1", "shell-a", by="lane-a")
    assert not ok and "lease" in msg


def test_a_proven_token_identity_is_never_remapped(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    proof = ID.Credential(name="shell-a", role="agent", token_id="t1", operator=False)
    with ID.with_credential(proof):
        assert _who(two_lanes, "").id == "shell-a" and _who(two_lanes, "").source == "token"


def test_an_alias_never_changes_whether_a_call_is_an_agents(two_lanes):
    """Person-only acts key on the marker, which does not read the alias at all."""
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    assert ID.agent_marker("shell-a"), "an explicit alias name is still an agent's call"
    assert ID.is_agent("shell-a")


def test_a_person_only_act_still_refuses_an_alias(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    code, out, err = run_cli(two_lanes, "approvals", "approve", "Qnope", agent="shell-a")
    assert code == 3 and "person" in (out + err).lower(), out + err


def test_the_cli_declares_and_reports_the_alias(two_lanes):
    code, out, err = run_cli(
        two_lanes, "identify", "--alias", "shell-a", "--item", "T1", agent="lane-a"
    )
    assert code == 0, out + err
    code, out, err = run_cli(two_lanes, "identify", agent="shell-a")
    assert "lane-a" in out and "alias" in out, out + err


def test_the_cli_refuses_an_alias_of_someone_elses_lease(two_lanes):
    code, out, err = run_cli(
        two_lanes, "identify", "--alias", "shell-x", "--item", "T2", agent="lane-a"
    )
    assert code == 3, out + err
    assert _who(two_lanes, "shell-x").id == "shell-x"


def test_a_declaration_is_journalled_with_its_author(two_lanes):
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    notes = [
        e
        for e in EventLog(two_lanes, "r").read_all()
        if e.kind == "session.note" and e.data.get("source") == "identity.alias"
    ]
    assert len(notes) == 1 and notes[0].agent == "lane-a" and notes[0].data["by"] == "lane-a"
    assert "shell-a" in notes[0].data["text"] and "lane-a" in notes[0].data["text"]
    assert not _declare(two_lanes, "T2", "shell-x", by="lane-a")[0]  # a refusal journals nothing
    assert (
        len(
            [
                e
                for e in EventLog(two_lanes, "r").read_all()
                if e.data.get("source") == "identity.alias"
            ]
        )
        == 1
    )


def _seed_more(repo):
    EventLog(repo, "seed").append(
        "task.added", "T3", {"parent": "P1", "title": "T3", "globs": ["t3/*"]}
    )


def test_a_name_that_has_acted_as_itself_cannot_be_an_alias(two_lanes):
    _seed_more(two_lanes)
    _claim(two_lanes, "T3", "idle-lane")
    LC.release(two_lanes, "T3", agent="idle-lane")  # idle now, but a lane with a history
    ok, msg = _declare(two_lanes, "T1", "idle-lane", by="lane-a")
    assert not ok and "held a lease" in msg
    assert _who(two_lanes, "idle-lane").id == "idle-lane"


def test_a_name_that_acted_before_a_forced_note_is_never_mapped(two_lanes):
    _seed_more(two_lanes)
    _claim(two_lanes, "T3", "idle-lane")
    LC.release(two_lanes, "T3", agent="idle-lane")
    st = fold(EventLog(two_lanes, "r").read_all())
    EventLog(two_lanes, "lane-a").append(
        "session.note",
        "T1",
        {"item": "T1", "source": AL.SOURCE, "alias": "idle-lane",
         "lease_event": st.items["T1"].lease.event, "text": "forced"},
    )  # fmt: skip
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "idle-lane.json").write_text("{}")
    assert _who(two_lanes, "idle-lane").id == "idle-lane"


def test_two_racing_declarations_resolve_to_the_earliest(two_lanes):
    st = fold(EventLog(two_lanes, "r").read_all())
    for holder, item in (("lane-a", "T1"), ("lane-b", "T2")):
        EventLog(two_lanes, holder).append(
            "session.note",
            item,
            {"item": item, "source": AL.SOURCE, "alias": "bot",
             "lease_event": st.items[item].lease.event, "text": "race",
             "nonce": f"n-{item}"},
        )  # fmt: skip
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "bot.json").write_text("{}")
    assert _who(two_lanes, "bot").id == "lane-a"


def test_the_cli_json_form_is_json(two_lanes):
    code, out, err = run_cli(
        two_lanes, "--json", "identify", "--alias", "shell-a", "--item", "T1", agent="lane-a"
    )
    assert code == 0 and json.loads(out)["declared"] is True, out + err
    code, out, err = run_cli(
        two_lanes, "--json", "identify", "--alias", "shell-x", "--item", "T2", agent="lane-a"
    )
    assert code == 3 and json.loads(out)["declared"] is False, out + err


def test_a_name_that_only_ran_commands_may_be_aliased(two_lanes):
    """The COMP-ids case: the shell's derived name acted (notes, prompts) before anyone aliased it."""
    EventLog(two_lanes, "shell-a").append("session.note", "T1", {"item": "T1", "text": "hi"})
    assert _declare(two_lanes, "T1", "shell-a", by="lane-a")[0]
    assert _who(two_lanes, "shell-a").id == "lane-a"


def test_a_failed_index_write_leaves_no_authority_behind(two_lanes):
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "evil.json").mkdir()  # the index path is a directory: the write fails
    with pytest.raises(OSError):
        _declare(two_lanes, "T1", "evil", by="lane-a")
    assert not [e for e in EventLog(two_lanes, "r").read_all() if e.data.get("alias") == "evil"]
    assert _who(two_lanes, "evil").id == "evil"


def test_a_declaration_that_loses_a_race_is_refused_and_leaves_nothing_latent(
    two_lanes, monkeypatch
):
    """Alice's note lands between Bob's read and write: Bob is refused and revoked, so when
    Alice's lease ends Bob's note does not wake up."""
    st = fold(EventLog(two_lanes, "r").read_all())
    real = AL._bound
    calls = {"n": 0}

    def racing(events, leases, alias):
        calls["n"] += 1
        if calls["n"] == 1:  # Bob's pre-write check sees nothing; Alice's note lands next
            EventLog(two_lanes, "lane-a").append(
                "session.note",
                "T1",
                {"item": "T1", "source": AL.SOURCE, "alias": "bot",
                 "lease_event": st.items["T1"].lease.event, "text": "alice first",
                 "nonce": "n-alice"},
            )  # fmt: skip
        return real(events, leases, alias)

    monkeypatch.setattr(AL, "_bound", racing)
    ok, msg = _declare(two_lanes, "T2", "bot", by="lane-b")
    monkeypatch.setattr(AL, "_bound", real)
    assert not ok and "concurrently" in msg
    d = AL.alias_dir(two_lanes)
    assert (d / "bot.json").is_file()
    assert _who(two_lanes, "bot").id == "lane-a"
    LC.release(two_lanes, "T1", agent="lane-a")
    assert _who(two_lanes, "bot").id == "bot", "Bob's revoked note must not wake up"


def test_a_revocation_revokes_only_the_declaration_that_lost(two_lanes):
    """After a lost race, the same holder may declare the alias again once the winner is gone."""
    st = fold(EventLog(two_lanes, "r").read_all())
    EventLog(two_lanes, "lane-b").append(
        "session.note",
        "T2",
        {"item": "T2", "source": AL.SOURCE, "alias": "bot",
         "lease_event": st.items["T2"].lease.event, "nonce": "n-b", "text": "bob"},
    )  # fmt: skip
    EventLog(two_lanes, "lane-a").append(
        "session.note",
        "T1",
        {"item": "T1", "source": AL.SOURCE, "alias": "bot", "revoked": True,
         "revokes": "n-lost", "lease_event": st.items["T1"].lease.event, "text": "lost"},
    )  # fmt: skip
    LC.release(two_lanes, "T2", agent="lane-b")  # the winner is gone
    ok, msg = _declare(two_lanes, "T1", "bot", by="lane-a")
    assert ok, msg
    assert _who(two_lanes, "bot").id == "lane-a"


def test_a_declaration_without_a_nonce_is_never_honoured(two_lanes):
    st = fold(EventLog(two_lanes, "r").read_all())
    EventLog(two_lanes, "lane-a").append(
        "session.note",
        "T1",
        {"item": "T1", "source": AL.SOURCE, "alias": "evil",
         "lease_event": st.items["T1"].lease.event, "text": "no nonce"},
    )  # fmt: skip
    d = AL.alias_dir(two_lanes)
    d.mkdir(parents=True, exist_ok=True)
    (d / "evil.json").write_text("{}")
    assert _who(two_lanes, "evil").id == "evil"
