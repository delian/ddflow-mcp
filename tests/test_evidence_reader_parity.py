"""PS-evidence-readers-resolve (D-evidence-blobs-on): the readers that the first audit
(`test_evidence_key_readers.py`) did not reach. With `reviewed_paths`, `ci_scope`, `note` and
`baseline` out of line the shard holds `{"$blob": ..., "bytes": n}` where the value was, so a
reader that does not read the blob back sees a stub: a dict with none of the keys it asks for.
One test per reader, each asserting what the reader returns when the value is the real one."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.config import Config, LogConfig
from ddflow.core import blobref as B
from ddflow.core.model import fold
from ddflow.infra import blobstore as BS
from ddflow.infra.log import EventLog

KEYS = ["reviewed_paths", "ci_scope", "note", "baseline"]
ON = LogConfig(evidence_blobs=True, evidence_blob_keys=KEYS, evidence_blob_min_bytes=1)


@pytest.fixture(autouse=True)
def _only_this_tests_projects():
    BS._KNOWN_ROOTS.clear()
    yield
    BS._KNOWN_ROOTS.clear()


def _log(repo) -> EventLog:
    log = EventLog(repo, "a", log_cfg=ON)
    log.append("task.added", "T1", {"title": "t", "globs": ["a.py"]})
    return log


def _gate(log: EventLog, gate: str, outcome: str, **evidence):
    ev = log.append(f"gate.{outcome}", "T1", {"gate": gate, "reason": "r", "evidence": evidence})
    stubs = {k for k, _ in B.stubs(ev.data["evidence"])}
    assert stubs == set(evidence) & set(KEYS), "the fixture must really move the keys out"
    return ev


def _item(repo, gate: str, outcome: str, **evidence):
    log = _log(repo)
    _gate(log, gate, outcome, **evidence)
    return fold(log.read_all(), strict=False).items["T1"]


def test_complete_does_not_auto_answer_a_gate_whose_baseline_was_not_measured(repo):
    """`_only_unavailable` refuses the standing complete_unavailable answer for a failed gate
    whose comparison with the base could not run (`baseline.unmeasured`): a stub hides it."""
    from ddflow.api.lifecycle.complete import approval as AP

    it = _item(repo, "ci", "partial", baseline={"unmeasured": True, "why": "no base"})
    v = SimpleNamespace(unmet_gates=["ci"], blockers=["b"], coverage_gaps=["ci"])
    assert AP._only_unavailable(v, it) is False


def test_approval_request_shows_the_recorded_baseline_comparison(repo):
    """The person reads the baseline line of an approval ask as ddflow's own words: a stub
    printed 'baseline -: 0 new listed' for a comparison that was never made."""
    from ddflow.services.approvals import evidence as AE
    from ddflow.services.approvals.canon import Canon

    log = _log(repo)
    _gate(log, "ci", "partial", baseline={"compared": False, "why": "base not measurable"})
    st = fold(log.read_all(), strict=False)
    text = "\n".join(AE.lines(st, Canon(verb="complete.force", agent="a", item="T1"), 300))
    assert "baseline not compared (base not measurable)" in text


def test_ci_admission_reads_the_rate_of_a_run_whose_ci_scope_is_out_of_line(repo):
    """`measured_rates` feeds the selected-run slot decision; a stub made every run unmeasured."""
    from ddflow.services.ci import admission as AD

    scope = {
        "scope": "selected",
        "selected": 10,
        "always_s": 1.0,
        "workers": {"selected": {"n": 2}},
        "ran": {"selected": True},
    }
    log = _log(repo)
    _gate(log, "ci", "passed", ci_scope=scope, elapsed_s=100.0, waited_s=0.0, exit=0)
    assert AD.measured_rates(log.read_all(), Config.load(repo)) == [pytest.approx(19.8)]


def test_metrics_outcome_carries_the_note_of_a_gate_whose_note_is_out_of_line(repo):
    """The metrics paths print each step's note; a stub would be printed as a dict."""
    from ddflow.services.metrics import facts as F

    log = _log(repo)
    ev = _gate(log, "docs", "passed", note="README section X")
    out = F._outcome(1.0, ev)
    assert out is not None and out.note == "README section X"


def test_completion_report_row_shows_the_note_of_a_hand_recorded_gate(repo):
    from ddflow.services import report_gates as RG

    it = _item(repo, "docs", "passed", note="README section X")
    row = RG._row("docs", it.gates["docs"], Config.load(repo))
    assert row["by_hand"] is True and row["note"] == "README section X"


def test_triage_compares_the_files_the_round_reviewed_not_the_stub(repo, monkeypatch, tmp_path):
    """`_filtered_moved` (reviewed_other_tree, the triage/sync stale check) hands the round's
    `reviewed_paths` to `snapshot_differing`: the stub's own keys would read as moved paths."""
    from ddflow.api.review import triaging as T

    it = _item(repo, "critic", "failed", reviewed_paths={"a.py": "h1"})
    seen = []
    monkeypatch.setattr(T, "changed_paths", lambda r, i: ["a.py"])
    monkeypatch.setattr(T.RP, "snapshot_differing", lambda rec, wt, now: seen.append(rec) or [])
    cfg = Config.load(repo)
    moved = T._filtered_moved(repo, it, tmp_path, it.gates["critic"].evidence, cfg)
    assert seen == [{"a.py": "h1"}] and moved == []


def test_show_gives_the_recorded_evidence_not_the_reference(repo):
    """`ddflow show` prints each gate's evidence: with the key out of line the body held the
    stub, so a reader of `show` could not see the note, the baseline or the scope."""
    from ddflow.api.reporting import records as REC

    log = _log(repo)
    _gate(log, "docs", "passed", note="README section X")
    _gate(log, "ci", "partial", baseline={"red": True}, ci_scope={"scope": "full"})
    gates = REC.show(repo, "T1", agent="a").data["item"]["gates"]
    assert gates["docs"]["evidence"]["note"] == "README section X"
    assert gates["ci"]["evidence"]["baseline"] == {"red": True}
    assert gates["ci"]["evidence"]["ci_scope"] == {"scope": "full"}


def test_show_says_so_when_a_blob_is_missing(repo):
    """A missing blob reads as unavailable in `show`, never as an empty value."""
    from ddflow.api.reporting import records as REC

    log = _log(repo)
    ev = _gate(log, "docs", "passed", note="README section X")
    ((_key, ref),) = list(B.stubs(ev.data["evidence"]))
    BS.BlobStore(Path(repo)).remove(ref)
    shown = REC.show(repo, "T1", agent="a").data["item"]["gates"]["docs"]["evidence"]
    assert "unavailable" in str(shown["note"]) and shown["blobs_unavailable"] == ["note"]


# Structural guard (PS-evidence-readers-resolve). A line that reads one of these evidence keys off a
# RECORDED gate must read the blob back (`LB.full` / `LB.value`). The sites below read something that
# is not a recorded gate, or a value that is read through `LB` before it gets there.
_READ = re.compile(
    r"""\.get\((?:["'](?:ci_scope|baseline|reviewed_paths)["']|RP\.REVIEWED_PATHS_FIELD)\)"""
)
_NOT_A_RECORD = {
    "ddflow/api/gate_baseline.py": "the evidence of the run being recorded now, not yet written",
    "ddflow/api/gates/_execute.py": "the evidence of the run being recorded now, not yet written",
    "ddflow/api/review/scope.py": "`last` is `_last_review`, which reads through LB.full",
    "ddflow/services/perf/suitewaste.py": "truthiness only, and a stub is non-empty as the value was",
    "ddflow/surfaces/declared/arch_deps.py": "an architecture-check argument, not gate evidence",
}


def test_every_read_of_a_blob_able_key_off_a_recorded_gate_reads_the_blob_back():
    root = Path(__file__).resolve().parents[1] / "ddflow"
    bare = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).as_posix()
        if rel in _NOT_A_RECORD:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _READ.search(line) and "LB." not in line and "_blob_value" not in line:
                bare.append(f"{rel}:{n}: {line.strip()}")
    assert not bare, "reads a possible blob stub as the value:\n" + "\n".join(bare)
