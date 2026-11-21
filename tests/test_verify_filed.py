"""`ddflow verify-filed`: a report's claim that records were filed, read back from the state
(VR-verify-filed, rule r-never-trust-reports). Falsifier: a missing id reported OK."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.api.verify_filed import verify_filed
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.services import verify_filed as VF

_TASK = "--title"


@pytest.fixture
def filed(repo):
    """P1 and P2 phases; T1..T3 filed under P1 (T2 needs T1, T3 needs T1 and T2), tagged wave."""
    assert run_cli(repo, "init")[0] == 0
    for p in ("P1", "P2"):
        assert run_cli(repo, "phase", "add", p, _TASK, p)[0] == 0
    run_cli(repo, "task", "add", "T1", _TASK, "t1", "--phase", "P1", "--tags", "wave:1,no-deps")
    run_cli(
        repo, "task", "add", "T2", _TASK, "t2", "--phase", "P1", "--needs", "T1", "--tags", "wave:2"
    )
    run_cli(
        repo,
        "task",
        "add",
        "T3",
        _TASK,
        "t3",
        "--phase",
        "P1",
        "--needs",
        "T1,T2",
        "--tags",
        "wave:3",
    )
    return repo


def _status(out: O.Outcome) -> dict[str, str]:
    return {r["id"]: r["status"] for r in out.data["records"]}


def test_three_of_five_exist_reports_two_missing_and_exits_one(filed):
    out = verify_filed(filed, ids=["T1", "T2", "T3", "T4", "T5"])
    assert out.exit == O.FAIL
    assert _status(out) == {"T1": "OK", "T2": "OK", "T3": "OK", "T4": "MISSING", "T5": "MISSING"}
    assert out.data["counts"] == {"OK": 3, "MISSING": 2, "WRONG": 0}


def test_a_missing_id_is_never_ok(filed):
    out = verify_filed(filed, ids=["T-NOPE"], phase="P1", kind="task")
    assert _status(out) == {"T-NOPE": "MISSING"} and out.exit == O.FAIL


def test_all_present_exits_zero(filed):
    assert verify_filed(filed, ids=["T1", "T2"], phase="P1", kind="task").exit == O.OK


def test_wrong_phase_names_both_values(filed):
    out = verify_filed(filed, ids=["T1"], phase="P2")
    assert out.exit == O.FAIL
    (v,) = out.data["records"]
    assert v["status"] == "WRONG"
    assert v["mismatches"] == [{"field": "phase", "expected": "P2", "found": "P1"}]
    assert "expected 'P2', found 'P1'" in out.reason


def test_wrong_needs_and_tag_are_wrong_with_both_values(filed, tmp_path):
    manifest = tmp_path / "m.toml"
    manifest.write_text(
        '[[record]]\nid = "T3"\nneeds = ["T1"]\ntags = ["wave:9"]\n'
        '[[record]]\nid = "T2"\nneeds = ["T1"]\ntags = ["wave:2"]\n'
    )
    out = verify_filed(filed, manifest=str(manifest))
    assert out.exit == O.FAIL
    assert _status(out) == {"T3": "WRONG", "T2": "OK"}
    by = {m["field"]: m for m in out.data["records"][0]["mismatches"]}
    assert by["needs"] == {"field": "needs", "expected": ["T1"], "found": ["T1", "T2"]}
    assert by["tags"]["expected"] == ["wave:9"] and by["tags"]["found"] == ["wave:3"]


def test_needs_superset_accepts_extra_dependencies(filed, tmp_path):
    exp = [{"id": "T3", "needs": ["T1"]}]
    st = _state(filed)
    assert VF.check(st, exp).counts["WRONG"] == 1
    assert VF.check(st, exp, needs_match="superset").all_ok


def _state(repo):
    from ddflow.api._base import _load

    return _load(repo)[2]


def test_manifest_naming_a_record_of_another_kind_is_wrong(filed):
    st = _state(filed)
    res = VF.check(st, [{"id": "P1", "kind": "task"}, {"id": "T1", "kind": "phase"}])
    kinds = [
        (v.id, v.status, v.mismatches[0].expected, v.mismatches[0].found) for v in res.verdicts
    ]
    assert kinds == [("P1", "WRONG", "task", "phase"), ("T1", "WRONG", "phase", "task")]


def test_defaults_apply_and_a_record_overrides_them(filed, tmp_path):
    m = tmp_path / "m.toml"
    m.write_text(
        '[defaults]\nphase = "P1"\nkind = "task"\n[[record]]\nid = "T1"\n[[record]]\nid = "T2"\nphase = "P2"\n'
    )
    out = verify_filed(filed, manifest=str(m))
    assert _status(out) == {"T1": "OK", "T2": "WRONG"}


def test_json_manifest_and_a_bare_list(filed, tmp_path):
    m = tmp_path / "m.json"
    m.write_text(json.dumps([{"id": "T1", "phase": "P1"}, {"id": "TX"}]))
    assert _status(verify_filed(filed, manifest=str(m))) == {"T1": "OK", "TX": "MISSING"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[[record]]\nid = 3\n",
        '[[record]]\nid = "T1"\nphaes = "P1"\n',
        "not toml [",
        'defaults = false\n[[record]]\nid = "T1"\n',  # a falsy non-table is not "no defaults"
    ],
)
def test_an_unusable_manifest_is_exit_two_never_a_pass(filed, tmp_path, text):
    m = tmp_path / "m.toml"
    m.write_text(text)
    assert verify_filed(filed, manifest=str(m)).exit == O.NOTHING


def test_a_missing_manifest_file_is_exit_two(filed):
    assert verify_filed(filed, manifest="nope.toml").exit == O.NOTHING


def test_an_unreadable_log_is_exit_two_not_zero(filed, monkeypatch):
    import ddflow.api.verify_filed as mod

    def boom(*a, **k):
        raise OSError("log shard unreadable")

    monkeypatch.setattr(mod, "_load", boom)
    out = verify_filed(filed, ids=["T1"])
    assert out.exit == O.NOTHING and "unreadable" in out.reason


def test_ids_and_manifest_together_or_neither_are_refused(filed, tmp_path):
    assert verify_filed(filed).exit == O.REFUSED
    assert verify_filed(filed, ids=["T1"], manifest=str(tmp_path / "m.toml")).exit == O.REFUSED


def test_the_record_cap_refuses(filed):
    from conftest import write_config

    write_config(filed, [("verify.filed_max_records", "2")])
    assert verify_filed(filed, ids=["T1", "T2", "T3"]).exit == O.REFUSED


def test_cli_prints_each_record_and_exits_one(filed):
    code, out, err = run_cli(filed, "verify-filed", "T1", "T9", "--phase", "P1")
    assert code == 1
    assert "OK      T1" in out + err and "MISSING T9" in out + err


def test_knobs_are_declared_with_defaults():
    v = Config().verify
    assert (v.filed_needs_match, v.filed_max_records) == ("exact", 500)
    assert "background" in v.no_claim_phrases


def test_the_shipped_manifest_parses_and_names_every_filing():
    from pathlib import Path

    exps = VF.load(Path(__file__).resolve().parents[1] / "docs/ddflow/verify-filed-manifest.toml")
    ids = {e["id"] for e in exps}
    assert {"P-segments", "SEG-docs", "CFG-docs", "C6-env-reads"} <= ids
    assert all(e.get("phase") for e in exps if e["id"] != "P-segments")


def test_the_docs_name_the_command_and_every_knob():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    topic = (root / "ddflow/templates/prompts/help/verify-filed.md").read_text("utf-8")
    readme = (root / "README.md").read_text("utf-8")
    for knob in ("filed_needs_match", "filed_max_records", "no_claim_phrases"):
        assert knob in topic
    assert "ddflow verify-filed" in readme and "ddflow verify-filed" in topic


def test_a_bare_string_is_one_id_and_one_tag_not_its_letters():
    exps = VF.expectations("A1", tags="wave:1")
    assert exps == [{"id": "A1", "tags": ["wave:1"]}]


def test_the_surface_call_keeps_a_bare_string_tag_whole(filed, monkeypatch):
    from ddflow.surfaces.declared import verify_filed as SURF

    seen = {}
    monkeypatch.setattr(
        "ddflow.api.verify_filed_check", lambda repo, **kw: seen.update(kw) or O.ok("x")
    )
    SURF._call(filed, {"ids": "T1", "tag": "wave:1"}, "")
    assert seen["tags"] == ["wave:1"]


def test_a_non_string_kind_is_a_manifest_error_not_a_crash():
    with pytest.raises(VF.ManifestError):
        VF.parse('[[record]]\nid = "T1"\nkind = ["bug"]\n', toml=True)


def test_comma_separated_ids_in_one_string_are_split(filed):
    from ddflow.surfaces.declared.verify_filed import _call

    out = _call(filed, {"ids": "T1,T2,T9"}, "")
    assert _status(out) == {"T1": "OK", "T2": "OK", "T9": "MISSING"}


def test_the_documented_toml_example_is_read_as_records(filed, tmp_path):
    topic = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "ddflow/templates/prompts/help/verify-filed.md"
    ).read_text("utf-8")
    block = topic.split("    [defaults]", 1)[1].split("\n\n", 1)[0]
    text = "[defaults]" + block
    exps = VF.parse(text, toml=True)
    assert [e["id"] for e in exps] == ["T1"] and exps[0]["phase"] == "P-x"


def test_a_bug_expected_but_the_id_is_a_lesson_is_wrong_not_missing(filed):
    st = _state(filed)
    st.lessons["L-x"] = object()
    (v,) = VF.check(st, [{"id": "L-x", "kind": "bug"}]).verdicts
    assert v.status == "WRONG" and v.mismatches[0].found == "lesson"


def test_a_work_item_expected_as_a_bug_is_wrong_kind_not_missing(filed):
    (v,) = VF.check(_state(filed), [{"id": "T1", "kind": "bug"}]).verdicts
    assert v.status == "WRONG" and (v.mismatches[0].expected, v.mismatches[0].found) == (
        "bug",
        "task",
    )
