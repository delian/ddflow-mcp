"""Baseline-red failure-text signatures, cached base entries and new offenders (split from test_gate_baseline_red.py)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gate_baseline_red_support import ID, _project, _sha


def test_a_new_offender_in_an_already_red_test_is_new_not_baseline_red(repo) -> None:
    """B-baseline-red-hides-new-offender-in-red-ratchet: baseline-red compared failing test
    ids only, so a branch that added a NEW offender to a test already red on the base read as
    baseline-red (still_failing) and the new offender went unseen. The comparison must look
    at the failure text too: a test the base also fails, but differently, is a new failure."""
    from ddflow.services.gates.defs import GateDef

    _project(repo)  # test_a fails on the base too
    from ddflow.api import gate_baseline as GB

    base_text = "assert 1 == 2"
    branch_text = (
        base_text + "\nNEW or grown interface call site(s): program git in ddflow/infra/gitbatch.py"
    )
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=0, baseline_red_auto="on"))
    ev: dict = {"failed_tests": [ID], "failed_reasons": {ID: branch_text}}
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: base_text},
                "summary": ["1 failed in 0.1s"],
            },
        )

    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "failed", why
    assert ID in why
    found = ev["baseline"]
    assert found["red"] is False
    assert found["still_failing"] == [] and ID in found["different"]
    assert ID in found["new_failures"]


def test_a_new_cause_hidden_by_a_truncated_failure_text_is_not_baseline_red(repo) -> None:
    """B-baseline-red-hides-new-cause: a FAILED reason was cut to ``LINE_CHARS`` chars when the
    gate stored it, so a ratchet's long message displayed byte-identically on the branch and
    the base while the offending file/site differed below the cut -- baseline-red hid the
    branch's new offender (which turns red again once the base is fixed). The reason is now kept
    WHOLE, so a different full reason is a new offender."""
    from ddflow.services.gates.defs import GateDef

    _project(repo)  # test_a fails on the base too
    from ddflow.api import gate_baseline as GB
    from ddflow.services import flakes as FK
    from ddflow.services.flakes import LINE_CHARS

    # Same display prefix each side, different cause past the cut.
    branch_full = "ratchet grew:" + "x" * LINE_CHARS + "clients.py"
    base_full = "ratchet grew:" + "x" * LINE_CHARS + "hookio.py"
    assert branch_full[:LINE_CHARS] == base_full[:LINE_CHARS]
    # The gate keeps the WHOLE reason, so the baseline comparison sees the difference.
    ev: dict = FK.failure_evidence(f"FAILED {ID} - {branch_full}\n1 failed in 0.1s\n")
    assert ev["failed_reasons"][ID] == branch_full  # not cut to LINE_CHARS

    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=0,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: base_full},
                "summary": ["1 failed in 0.1s"],
            },
        )

    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "failed", why
    assert ID in why
    found = ev["baseline"]
    assert found["red"] is False and found["still_failing"] == [] and ID in found["different"]
    assert ID in found["new_failures"]


def test_the_same_failure_text_on_the_base_is_still_baseline_red(repo) -> None:
    """The counterpart: a test whose failure text is byte-identical on the base stays
    baseline-red -- the text comparison must not turn a timing flake into a new offender."""
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    text = "assert 1 == 2"
    from ddflow.api import gate_baseline as GB

    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=0,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    ev: dict = {"failed_tests": [ID], "failed_reasons": {ID: text}}
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: text},
                "summary": ["1 failed in 0.1s"],
            },
        )

    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "partial", why
    assert ev["baseline"]["red"] is True and ev["baseline"]["still_failing"] == [ID]


def test_a_red_id_whose_failure_text_is_absent_on_either_side_is_uncompared(repo) -> None:
    """B0f41a2f1d6 tightening: when the branch run left NO failure text for a red id
    (`failed_reasons` lacks it), `_differs` cannot claim "not different" is a match, so
    `_tally` marks the id uncompared -- red stays true (the id did fail on the base) but the
    whole-vs-whole comparison never happened. An auto-accept that rests on that comparison
    (a full selection whose reach cannot be told) must treat the id as not compared."""
    from ddflow.services.gates import baseline_red as BR

    known = {ID: True}  # measured: it fails on the base too
    branch_missing = BR._tally([ID], known, before={}, onbase={ID: "assert 1 == 2"})
    assert branch_missing["red"] is True  # no DIFFERENCE was detected...
    assert branch_missing["uncompared"] == [ID]  # ...only because the branch text was absent
    assert branch_missing["different"] == [] and ID in branch_missing["still_failing"]
    # The symmetric side: the base measured it failing but kept no reason text of its own.
    base_missing = BR._tally([ID], known, before={ID: "assert 1 == 2"}, onbase={})
    assert base_missing["red"] is True and base_missing["uncompared"] == [ID]


def test_a_legacy_cut_base_cache_entry_is_remeasured_not_guessed(repo) -> None:
    """B-baseline-red-hides-new-cause legacy sensitive: a base entry cached BEFORE the reason was
    kept whole stored it cut to ``LINE_CHARS``. That cut text cannot say whether the base's
    whole reason agreed with the branch past the cut, so the id is RE-MEASURED on the base (the
    current code stores the whole reason) instead of being trusted either way."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.flakes import LINE_CHARS
    from ddflow.services.gates import baseline as BL
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    whole = "ratchet grew:" + "x" * LINE_CHARS + "clients.py"  # the branch's whole reason
    cut = whole[:LINE_CHARS]  # what the pre-fix flakes.py cached: cut, past-the-cap cause lost
    assert len(cut) == LINE_CHARS
    sha = _sha(repo, "main")
    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=3600,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")
    # A legacy entry already measured before the reason was kept whole: the pre-marker format
    # is a 3-element ``[failed, measured_at, text]`` list cut to ``LINE_CHARS`` with no WHOLE
    # marker. Written raw: ``cache_store`` now stamps the marker, so it cannot fake one.
    path = BL._path(repo, sha, gdef.command)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sha": sha, "ids": {ID: [True, time.time(), cut]}}))

    measured = []

    def run(g, where=None):
        measured.append(where)
        # The base re-measured with the CURRENT code keeps the WHOLE reason.
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: whole},
                "summary": ["1 failed in 0.1s"],
            },
        )

    ev: dict = {"failed_tests": [ID], "failed_reasons": {ID: whole}}
    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert measured, "a legacy cut entry is re-measured, never guessed"
    assert outcome == "partial", why  # the base's whole reason equals the branch's: same cause
    assert ev["baseline"]["red"] is True and ev["baseline"]["still_failing"] == [ID]


def test_a_whole_cause_of_exactly_line_chars_is_not_remeasured(repo) -> None:
    """B60e9e09308: a WHOLE failure text that happens to be exactly ``LINE_CHARS`` long is a
    genuine whole reason, not a legacy cut-to-that-length; its WHOLE marker keeps it cached, so
    it is NOT re-run on the base every gate execution."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.flakes import LINE_CHARS
    from ddflow.services.gates import baseline as BL
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    whole = "ratchet grew:" + "x" * (LINE_CHARS - len("ratchet grew:"))  # whole text AT the cap
    assert len(whole) == LINE_CHARS
    sha = _sha(repo, "main")
    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=3600,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")
    BL.cache_store(repo, sha, {ID: True}, 3600, gdef.command, {ID: whole})

    measured = []

    def run(g, where=None):
        measured.append(where)
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: whole},
                "summary": ["1 failed in 0.1s"],
            },
        )

    ev: dict = {"failed_tests": [ID], "failed_reasons": {ID: whole}}
    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert not measured, "a whole 240-char reason is trusted, never re-measured"
    assert outcome == "partial", why  # the same whole reason on the base: still baseline-red
    assert ev["baseline"]["red"] is True and ev["baseline"]["still_failing"] == [ID]


def test_a_cached_base_signature_still_spots_a_new_offender(repo) -> None:
    """A base id already cached WITH its failure text is compared on later runs too: the cache
    stores the signature beside the bool, so a new offender on the same base sha is not hidden
    behind the cached hit (B-baseline-red-hides-new-offender-in-red-ratchet)."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    base_text = "assert 1 == 2"
    branch_text = (
        base_text + "\nNEW or grown interface call site(s): program git in ddflow/infra/gitbatch.py"
    )
    cfg = SimpleNamespace(
        gates=SimpleNamespace(
            baseline_cache_ttl_s=3600,
            baseline_red_auto="on",
            unit_tests_max_files=100,
            unit_tests_hub_importers=100,
            unit_tests_max_hops=2,
            unit_tests_name_max_tests=30,
        )
    )
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        return (
            "failed",
            {
                "exit": 1,
                "failed_tests": [ID],
                "failed_reasons": {ID: base_text},
                "summary": ["1 failed in 0.1s"],
            },
        )

    # First run: the branch shows the SAME text, so it is baseline-red and the base text is cached.
    ev: dict = {"failed_tests": [ID], "failed_reasons": {ID: base_text}}
    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "partial", why
    assert ev["baseline"]["red"] is True

    # Second run, same base sha (cache hit): the branch CHANGED the failure text.
    ev = {"failed_tests": [ID], "failed_reasons": {ID: branch_text}}
    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "failed", why
    assert ev["baseline"]["red"] is False and ID in ev["baseline"]["different"]


def test_a_command_that_is_no_pytest_stays_failed_and_claims_nothing_new(repo) -> None:
    """No probe exists for it, so there is no measurement to lose: the failure stands as it was."""
    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    _project(repo)
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=0, baseline_red_auto="on"))
    ev: dict = {"failed_tests": [ID]}
    gdef = GateDef(id="unit_tests", command="make check")
    it = SimpleNamespace(id="T1", base="main")
    outcome, why = GB.apply(repo, cfg, "w", it, "unit_tests", gdef, "failed", ev, None, False)
    assert outcome == "failed" and "new failure" not in why
    assert "new_failures" not in ev["baseline"] and not ev["baseline"].get("unmeasured")


_PASSING_DRY_RUN = (
    "tests/test_upgrade_dry_run_diagnostics.py::test_a_passing_dry_run_writes_no_diagnostics"
)
_MISSING_OLD_DDFLOW = (
    "tests/test_upgrade_dry_run_diagnostics.py::"
    "test_a_rehearsal_that_could_not_run_explains_itself_too_but_a_missing_old_ddflow_does_not"
)


def _scoped_report_reason(root: str, *, separator: str = "/", leaf: str = "dry0") -> str:
    """A Report public failure signature whose only location is a private pytest basetemp."""
    parts = [root.rstrip("/\\"), "popen-gw0", leaf, "diag", "20261127T000000000000Z-0123abcd.json"]
    source = separator.join(parts) + "'.exit_code"
    return f"+  where 1 = Report(source='{source}"


def test_beef4acf93d_scoped_pytest_roots_are_one_baseline_signature() -> None:
    """Beef4acf93d: lane/run-index/private-root variants of one Report are not new offenders."""
    from ddflow.services.gates import baseline_red as BR

    candidate_root = "$HOME/src/ddflow/nested/private/lane-a/pytest-of-ana/pytest-6"
    base_root = "/srv/base/other-scope/lane-b/pytest-of-bob/pytest-0"
    windows_root = r"D:\base\private\lane-c\pytest-of-cid\pytest-12"
    before = {
        _PASSING_DRY_RUN: _scoped_report_reason(candidate_root),
        _MISSING_OLD_DDFLOW: _scoped_report_reason(
            windows_root, separator="\\", leaf="test_a_rehearsal_that_could_no0"
        ),
    }
    onbase = {
        _PASSING_DRY_RUN: _scoped_report_reason(base_root)
        .replace("popen-gw0", "popen-gw3")
        .replace("Z-0123abcd.json", "Z-cafebabe.json"),
        _MISSING_OLD_DDFLOW: _scoped_report_reason(
            candidate_root, leaf="test_a_rehearsal_that_could_no0"
        ).replace("Z-0123abcd.json", "Z-deadbeef.json"),
    }
    ids = [_MISSING_OLD_DDFLOW, _PASSING_DRY_RUN]

    # The exact public test ids, exit-1 Report shape, severity and diagnostic payload are unchanged;
    # only admitted scoped locations (including POSIX and Windows spellings) vary.
    assert list(before) != ids  # input order cannot make the comparison pass accidentally
    assert BR._tally(ids, dict.fromkeys(ids, True), before, onbase) == {
        "red": True,
        "still_failing": ids,
        "different": [],
        "unmeasured": [],
        "uncompared": [],
    }

    # The exact preserved public-signature shapes additionally contain home redaction, pytest's
    # own ellipsis and a truncated generated diagnostic timestamp. They are still one defect.
    preserved_candidate = {
        _PASSING_DRY_RUN: "+  where 1 = Report(source='$HOME/src/ddflow/.ddflow/local/"
        "tmp-b435-finalci/kilo-bug-lanes-coordinator/pytest-of-delian/pyte...finalci/"
        "kilo-bug-lanes-coordinator/pytest-of-delian/pytest-6/popen-gw0/dry0/diag/20261127T2346380",
        _MISSING_OLD_DDFLOW: "+  where 1 = Report(source='$HOME/src/ddflow/.ddflow/local/"
        "tmp-b435-finalci/kilo-bug-lanes-coordinator/pytest-of-delian/pyte...dinator/"
        "kilo-bug-lanes-coordinator/pytest-of-delian/pytest-6/popen-gw0/"
        "test_a_rehearsal_that_could_no0/diag/20261127T2345124",
    }
    preserved_base = {
        _PASSING_DRY_RUN: "+  where 1 = Report(source='$HOME/src/ddflow/.ddflow/local/"
        "tmp-b435-baseline2be/fix-b435-bounded-temp/pytest-of-delian/pytes...-baseline2be/"
        "fix-b435-bounded-temp/pytest-of-delian/pytest-0/popen-gw0/dry0/diag/20261127T2325576",
        _MISSING_OLD_DDFLOW: "+  where 1 = Report(source='$HOME/src/ddflow/.ddflow/local/"
        "tmp-b435-baseline2be/fix-b435-bounded-temp/pytest-of-delian/pytes...ed-temp/"
        "fix-b435-bounded-temp/pytest-of-delian/pytest-0/popen-gw0/"
        "test_a_rehearsal_that_could_no0/diag/20261127T2324354",
    }
    assert BR._tally(ids, dict.fromkeys(ids, True), preserved_candidate, preserved_base) == {
        "red": True,
        "still_failing": ids,
        "different": [],
        "unmeasured": [],
        "uncompared": [],
    }
    bare_candidate = (
        "report dir PosixPath('/ci/lanes/B435/private/scoped/pytest-of-runner/pytest-7/"
        "test_upgrade_dry_run_diagnostics0')"
    )
    bare_base = bare_candidate.replace("B435", "B436").replace("pytest-7", "pytest-0")
    assert BR._same_failure(bare_candidate, bare_base) is True

    from ddflow.services import upgrade_dryrun as DR

    windows = DR.Report(
        source=r"D:\base\private\lane-c\pytest-of-cid\pytest-12\popen-gw0\dry0\diag\x.json",
        from_commit="same-source",
        new_label="new",
        old_label="old",
    )
    posix = DR.Report(
        source="/srv/base/private/lane-d/pytest-of-cid/pytest-0/popen-gw3/dry0/diag/x.json",
        from_commit="same-source",
        new_label="new",
        old_label="old",
    )
    assert r"\\popen-gw0" in repr(windows)  # the real Report repr escapes every separator
    assert BR._same_failure(repr(windows), repr(posix)) is True

    direct_first = (
        "report=/tmp/pytest-of-u/pytest-0/20240101T120000123456Z-abcd1234/reports/run.json"
    )
    direct_second = (
        "report=/tmp/pytest-of-u/pytest-1/20240102T130000999999Z-1234abcd/reports/run.json"
    )
    assert BR._same_failure(direct_first, direct_second) is True
    short_root = "scope=/bt/pytest-of-runner/pytest-0/test_upgrade_dry_run_diagnost0/x"
    assert BR._same_failure(short_root, short_root.replace("pytest-0", "pytest-1")) is True
    bare_root = "basetemp=/ci/lane-a/pytest-of-ci/pytest-12"
    changed_root = bare_root.replace("lane-a", "lane-b").replace("pytest-12", "pytest-37")
    assert BR._same_failure(bare_root, changed_root) is True
    partial_workdir = bare_root + "/test_upgrade_dry_ru"
    assert BR._same_failure(partial_workdir, changed_root + "/test_upgrade_dry_ru") is True
    cut_first = "Report(source='/tmp/pytest-of-u/pytest-3/test_a0/20240101T1010107...', exit=1)"
    cut_second = "Report(source='/tmp/pytest-of-u/pytest-8/test_a0/20240102T2020201...', exit=1)"
    assert BR._same_failure(cut_first, cut_second) is True
    private_direct = (
        "Report(source='/ci/lane-a/pytest-of-ci/pytest-12/"
        "20261127T000000000000Z-0123abcd/reports/run.json', exit=1)"
    )
    private_direct_base = private_direct.replace("lane-a", "lane-b").replace(
        "20261127T000000000000Z-0123abcd", "20261128T010101010101Z-deadbeef"
    )
    assert BR._same_failure(private_direct, private_direct_base) is True
    from ddflow.services.ci.failure_text import normalise

    assert normalise(bare_root + ".") == "basetemp=<pytest-tmp>."


def test_beef4acf93d_scoped_normalization_keeps_real_offenders() -> None:
    """Beef4acf93d: no diagnostic, root, name or warning change is hidden by path normalizing."""
    from ddflow.services.gates import baseline_red as BR

    root = "/workspace/candidate/private/lane-a/pytest-of-ana/pytest-6"
    matching = _scoped_report_reason(root)
    variants = {
        "exit": matching.replace("where 1 =", "where 2 ="),
        "report_shape": matching.replace("Report(", "Result("),
        "source_text": matching.replace("dry0", "other0"),
        "diagnostic_file": matching.replace("20261127T000000000000Z-0123abcd", "changed"),
        "warning_pair": matching + "\nUserWarning: a different warningPair(value)",
        "unadmitted_root": "+  where 1 = Report(source='/etc/not-a-scoped-temp/"
        "pytest-of-ana/pytest-6/dry0/diag/20261127T000000000000Z-run.json').exit_code",
    }
    for name, changed in variants.items():
        assert BR._same_failure(matching, changed) is False, name
    worker_prefix = matching.replace("popen-gw0", "popen-gw0-old")
    assert BR._same_failure(worker_prefix, worker_prefix.replace("gw0-old", "gw1-old")) is False
    timestamp_prefix = matching.replace(".json", ".extra")
    assert (
        BR._same_failure(
            timestamp_prefix,
            timestamp_prefix.replace("20261127", "20261128").replace("0123abcd", "deadbeef"),
        )
        is False
    )
    worker_branch = (
        "/private/a/pytest-of-u/pytest-3/worker0/test_example0/diag/"
        "20261127T000000000000Z-0123abcd.json"
    )
    worker_base = worker_branch.replace("worker0", "worker1").replace("0123abcd", "deadbeef")
    assert BR._same_failure(worker_branch, worker_base) is False
    from ddflow.services.ci.failure_text import normalise

    unadmitted = "/pytest-of-old/pytest-0/a/test_a1"
    assert normalise(unadmitted) == unadmitted
    direct_other = "/ci/lane-a/pytest-of-ci/pytest-12/not-a-run/reports/run.json"
    assert normalise(direct_other) == direct_other
    assert BR._tally([ID], {ID: False}, {ID: matching}, {})["red"] is False
    assert BR.candidate_ids("ci", "pytest", {"failed_tests": []}, False) == []
    assert BR._tally([ID], {}, {ID: matching}, {})["unmeasured"] == [ID]
