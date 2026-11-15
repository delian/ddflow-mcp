"""B-rc-lifecycle-guard: the record surface's weakening flag and operator-only ack, and the
read-only org-source guard (RC2, RC9).

The kind is a throwaway one (the `NOTE` from test_record_surface, with the three hooks); nothing
here is wired into the real CLI.
"""

from __future__ import annotations

import dataclasses
import json

import pytest
from test_record_surface import NOTE, _parser

from ddflow.api import _base
from ddflow.api import record_lifecycle as LC
from ddflow.api import records as R
from ddflow.core import outcome as O
from ddflow.surfaces import records as S


def _guarded():
    """NOTE with a weakening hook (level high -> low), an operator-only ack and a readonly hook
    that refuses records whose source is an ``org:*`` bundle."""
    return dataclasses.replace(
        NOTE,
        weakening=lambda before, after: (
            "level lowered" if before.get("level") == "high" and after.get("level") == "low" else ""
        ),
        operator_only=("ack",),
        readonly=lambda rec: (
            f"{rec.source} is an org bundle (revision r1); override it locally with a local kind"
            if (rec.source or "").startswith("org:")
            else ""
        ),
    )


@pytest.fixture
def kind():
    return _guarded()


def _add(repo, rid, level, *, agent=""):
    out = R.record_add(
        repo,
        _guarded(),
        rid,
        {"title": "A note", "body": "", "tags": [], "level": level},
        answer=None,
        agent=agent,
    )
    assert out.exit == O.OK, out.reason
    return out


def _events(repo, key):
    return [e for e in _base._load(repo)[0].read_all() if e.subject == key]


# -- weakening flag + ack ----------------------------------------------------------------


def test_an_agent_lowering_enforcement_is_flagged_until_the_operator_acks(repo, kind):
    _add(repo, "n1", "high")
    out = R.record_edit(repo, kind, "n1", {"level": "low"}, agent="kilo")
    assert out.exit == O.OK, out.reason

    show = R.record_show(repo, kind, "n1").data
    assert show["status"] == "active"
    assert show["weakening"] == "level lowered"
    assert show["awaiting_ack"] is True
    assert _events(repo, "skill:n1")[-1].data.get("weakening") == "level lowered"

    # an operator acknowledgement clears it
    assert R.record_ack(repo, kind, "n1", agent="").exit == O.OK
    show = R.record_show(repo, kind, "n1").data
    assert show["weakening"] == "" and show["awaiting_ack"] is False
    h = R.record_show(repo, kind, "n1").data["history"]
    assert h[-1]["event"] == "def.acked"
    assert any(e["event"] == "def.updated" and e["weakening"] == "level lowered" for e in h)


def test_an_operator_edit_is_not_flagged(repo, kind):
    _add(repo, "n1", "high")
    assert R.record_edit(repo, kind, "n1", {"level": "low"}, agent="").exit == O.OK
    show = R.record_show(repo, kind, "n1").data
    assert show["weakening"] == "" and show["awaiting_ack"] is False
    assert not any(e.data.get("weakening") for e in _events(repo, "skill:n1"))


def test_an_edit_that_does_not_weaken_is_not_flagged(repo, kind):
    _add(repo, "n1", "low")
    assert R.record_edit(repo, kind, "n1", {"level": "low"}, agent="kilo").exit == O.NOTHING
    assert R.record_show(repo, kind, "n1").data["awaiting_ack"] is False


def test_ack_refused_to_an_agent_with_an_explained_exit_3(repo, kind):
    _add(repo, "n1", "high")
    R.record_edit(repo, kind, "n1", {"level": "low"}, agent="kilo")
    out = R.record_ack(repo, kind, "n1", agent="kilo")
    assert out.exit == O.REFUSED
    assert "operator" in out.reason and "--agent kilo" in out.reason


def test_ack_with_nothing_pending_is_a_no_op(repo, kind):
    _add(repo, "n1", "low")
    assert R.record_ack(repo, kind, "n1", agent="").exit == O.NOTHING
    assert not any(e.kind == "def.acked" for e in _events(repo, "skill:n1"))


def test_a_kind_without_a_weakening_hook_is_never_flagged(repo):
    _add(repo, "n1", "high")
    assert R.record_edit(repo, NOTE, "n1", {"level": "low"}, agent="kilo").exit == O.OK
    assert R.record_show(repo, NOTE, "n1").data["awaiting_ack"] is False


# -- read-only org sources --------------------------------------------------------------


def _org(repo, kind, rid):
    """An org-sourced record: a definition whose provenance source is an org bundle."""
    from ddflow.api import defs as DEFS

    out = DEFS.def_record(
        repo,
        kind.def_kind,
        rid,
        {"title": "Org rule", "body": "", "tags": [], "level": "low"},
        source="org:acme:r1",
        agent="",
    )
    assert out.exit == O.OK, out.reason
    return out


def test_an_org_sourced_record_refuses_every_mutating_verb_naming_the_source(repo, kind):
    _org(repo, kind, "org1")
    calls = {
        "edit": lambda: R.record_edit(repo, kind, "org1", {"level": "high"}),
        "remove": lambda: R.record_remove(repo, kind, "org1", reason="r"),
        "revise": lambda: R.record_revise(
            repo, kind, "org1", {"title": "x", "body": "", "tags": [], "level": "low"}, reason="r"
        ),
        "merge": lambda: LC.record_merge(repo, kind, ["org1"], into="n1", reason="r"),
        "supersede": lambda: LC.record_supersede(repo, kind, "org1", by="n1", reason="r"),
        "ack": lambda: R.record_ack(repo, kind, "org1", agent=""),
    }
    # add a normal target so merge has somewhere to fold into
    R.record_add(
        repo,
        kind,
        "n1",
        {"title": "Target", "body": "", "tags": [], "level": "high"},
        answer=None,
    )
    for verb, call in calls.items():
        out = call()
        assert out.exit == O.REFUSED, verb
        assert "org:acme" in out.reason and "revision r1" in out.reason, (verb, out.reason)


def test_with_a_provider_registered_a_normal_record_still_mutates(repo, kind):
    assert (
        R.record_add(
            repo,
            kind,
            "n1",
            {"title": "A note", "body": "", "tags": [], "level": "high"},
            answer=None,
        ).exit
        == O.OK
    )
    assert R.record_edit(repo, kind, "n1", {"level": "low"}).exit == O.OK  # not org-sourced


def test_a_record_without_a_readonly_provider_is_not_refused(repo):
    _add(repo, "n1", "high")
    # NOTE has no readonly hook, so nothing changes
    assert R.record_edit(repo, NOTE, "n1", {"level": "low"}).exit == O.OK


# -- the surfaces ----------------------------------------------------------------------


def test_ack_gives_the_same_body_on_the_cli_and_the_tool(repo, kind, capsys):
    # two weakened records, one acked on each surface, so both comparisons are a REAL ack
    _add(repo, "n1", "high")
    R.record_edit(repo, kind, "n1", {"level": "low"}, agent="kilo")
    _add(repo, "n2", "high")
    R.record_edit(repo, kind, "n2", {"level": "low"}, agent="kilo")
    tool = S.record_commands(kind)[0]

    a = _parser(kind).parse_args(["--repo", str(repo), "--json", "note", "ack", "n1"])
    code = a.fn(a, __import__("ddflow.surfaces.context", fromlist=["Ctx"]).Ctx(a))
    cli_body = json.loads(capsys.readouterr().out)
    assert code == O.OK
    via_tool = tool.call(repo, {"verb": "ack", "id": "n2"}, "")
    assert via_tool.exit == O.OK
    # the two acks are of different records, so drop the id and compare the SHAPE
    cli_body.pop("id", None)
    tool_body = via_tool.body()
    tool_body.pop("id", None)
    assert cli_body == json.loads(json.dumps(tool_body))


def test_ack_is_refused_over_the_tool(repo, kind):
    _add(repo, "n1", "high")
    R.record_edit(repo, kind, "n1", {"level": "low"}, agent="conn")
    via_tool = S.record_commands(kind)[0].call(repo, {"verb": "ack", "id": "n1"}, "conn")
    assert via_tool.exit == O.REFUSED


def test_history_marks_the_weakening_and_the_ack(repo, kind):
    _add(repo, "n1", "high")
    R.record_edit(repo, kind, "n1", {"level": "low"}, agent="kilo")
    out = LC.record_history(repo, kind, "n1").data["entries"]
    assert out[-1]["weakening"] == "level lowered"
    R.record_ack(repo, kind, "n1", agent="")
    assert LC.record_history(repo, kind, "n1").data["entries"][-1]["event"] == "def.acked"


def test_old_logs_fold_unchanged(repo):
    """A log written before the guard existed folds with the weakening flag defaulted to ''."""
    k = R.RecordKind(
        name="oldnote",
        def_kind="skill",
        summary="s",
        fields=(R.FieldSpec("title"), R.FieldSpec("body", default="")),
    )
    R.declare(k)
    try:
        R.record_add(repo, k, "o1", {"title": "t", "body": "b"}, answer=None)
        show = R.record_show(repo, k, "o1").data
        assert show["weakening"] == "" and show["awaiting_ack"] is False
    finally:
        R.forget(k.name)
