from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _answered,
    _approved_row,
    _asked,
    _canon,
    _file,
    _native_answer_rows,
    _state,
    _state_row,
    _test_cfg,
    _transcript,
)

from ddflow.core.handlers.asks import asks_of
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import harness as H
from ddflow.services.ask import engine as E


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


@pytest.mark.parametrize("reverse_input", [False, True])
def test_equal_timestamps_from_independent_files_are_ambiguous(
    log, cfg, tmp_path, monkeypatch, reverse_input
):
    """Discovery order cannot break a cross-file tie, nor turn a denial into an approval."""
    row = _file(log, cfg)
    yes, no = H.labels(row["id"])
    at = "2026-12-01T00:00:00Z"
    answers = [
        H.Attested("first", yes, at, str(tmp_path / "first.jsonl")),
        H.Attested("second", no, at, str(tmp_path / "second.jsonl")),
    ]
    if reverse_input:
        answers.reverse()
    monkeypatch.setattr(H._core, "find_all", lambda config, request: answers)

    assert H.find(cfg, row) is None
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)
    assert asks_of(_state(log))[row["id"]]["state"] == "pending"


def test_relative_and_symlinked_roots_still_discover_real_transcripts(tmp_path, monkeypatch):
    from ddflow.infra.docindex import transcript_files

    monkeypatch.chdir(tmp_path)
    root = Path("relative-root")
    root.mkdir()
    answer = root / "answer.jsonl"
    answer.write_text("{}\n", encoding="utf-8")
    alias = Path("alias-root")
    alias.symlink_to(root.resolve(), target_is_directory=True)

    assert transcript_files([root], 0) == [answer]
    assert transcript_files([alias], 0) == [alias / "answer.jsonl"]
    outside = tmp_path / "genuine-scope"
    outside.mkdir()
    (outside / "escape.jsonl").write_text("{}\n", encoding="utf-8")
    (root / "escape.jsonl").symlink_to(outside / "escape.jsonl")
    assert transcript_files([alias], 0) == [alias / "answer.jsonl"]


def _answer_symlink_for_log(log, cfg, tmp_path):
    row = _file(log, cfg)
    yes, _no = H.labels(row["id"])
    root = Path(cfg.approvals.transcript_dirs[0])
    root.mkdir(parents=True, exist_ok=True)
    local = root / "placeholder.jsonl"
    local.write_text("", encoding="utf-8")
    alias = root / "answer.jsonl"
    alias.symlink_to(local)
    outside = tmp_path / "forged.jsonl"
    outside.write_text(
        json.dumps(_asked(row["text"])) + "\n" + json.dumps(_answered(row["text"], yes)) + "\n",
        encoding="utf-8",
    )
    return row, alias, outside


@pytest.mark.parametrize("escape_and_restore", [False, True])
def test_a_symlink_substitution_is_closed_at_the_read_boundary(
    log, cfg, tmp_path, monkeypatch, escape_and_restore
):
    row, alias, outside = _answer_symlink_for_log(log, cfg, tmp_path)
    local = alias.resolve()
    original_open = Path.open

    def swap_for_open(path, *args, **kwargs):
        if path != alias:
            return original_open(path, *args, **kwargs)
        alias.unlink()
        alias.symlink_to(outside)
        if not escape_and_restore:
            return original_open(path, *args, **kwargs)
        try:
            return original_open(path, *args, **kwargs)
        finally:
            alias.unlink()
            alias.symlink_to(local)

    monkeypatch.setattr(Path, "open", swap_for_open)
    assert H.find(cfg, row) is None


def test_a_restored_alias_cannot_validate_an_external_open_with_changed_stat(
    log, cfg, tmp_path, monkeypatch
):
    # Open out-of-root, restore the alias before resolve(), then swap it back before stat().
    row, alias, outside = _answer_symlink_for_log(log, cfg, tmp_path)
    inside = alias.resolve()
    original_open, original_resolve = Path.open, Path.resolve
    restored = False

    def open_external(path, *args, **kwargs):
        nonlocal restored
        if path != alias:
            return original_open(path, *args, **kwargs)
        alias.unlink()
        alias.symlink_to(outside)
        opened = original_open(path, *args, **kwargs)
        alias.unlink()
        alias.symlink_to(inside)
        restored = True
        return opened

    def resolve_then_external(path, *args, **kwargs):
        if path != alias or not restored:
            return original_resolve(path, *args, **kwargs)
        resolved = original_resolve(path, *args, **kwargs)
        alias.unlink()
        alias.symlink_to(outside)
        return resolved

    monkeypatch.setattr(Path, "open", open_external)
    monkeypatch.setattr(Path, "resolve", resolve_then_external)
    assert H.find(cfg, row) is None


@pytest.mark.parametrize("at", ["2026-02-01T00:00:00Z", ""])
def test_identical_answers_across_root_aliases_are_not_ambiguous(monkeypatch, cfg, tmp_path, at):
    target = tmp_path / "answer.jsonl"
    target.write_text("{}\n", encoding="utf-8")
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(target)
    earlier = H.Attested("first", "Approve Q1", at, str(target))
    repeated = H.Attested("repeat", "Approve Q1", at, str(alias))
    monkeypatch.setattr(H._core, "find_all", lambda config, row: [earlier, repeated])

    found = H.find(cfg, {})
    assert found is not None and found.answer == earlier.answer


def test_missing_timestamp_in_another_file_fails_closed(monkeypatch, cfg):
    older_approval = H.Attested(
        "older", "Approve Q1", "2026-02-01T00:00:00Z", "store.db", channel="session"
    )
    newer_denial = H.Attested("newer", "Deny Q1", "2026-03-01T00:00:00Z", "new.jsonl")
    unknown = H.Attested("unknown", "Approve Q1", "", "old.jsonl")
    monkeypatch.setattr(
        H._core, "find_all", lambda config, row: [unknown, newer_denial, older_approval]
    )

    assert H.find(cfg, {}) is None  # undated other-file hit makes cross-channel order incomparable


@pytest.mark.parametrize("reverse_input", [False, True])
def test_untimed_answer_after_equally_recent_files_is_ambiguous(monkeypatch, cfg, reverse_input):
    at = "2026-12-01T00:00:00Z"
    answers = [
        H.Attested("first", "deny", at, "first.jsonl"),
        H.Attested("second", "deny", at, "second.jsonl"),
        H.Attested("untimed", "approve", "", "second.jsonl"),
    ]
    if reverse_input:
        answers.reverse()
    monkeypatch.setattr(H._core, "find_all", lambda config, row: answers)

    assert H.find(cfg, {}) is None


def test_timestampless_channels_follow_actual_transcript_row_order(log, cfg):
    row = _file(log, cfg)
    yes, no = H.labels(row["id"])
    typed = {
        "type": "user",
        "uuid": "person-1",
        "origin": {"kind": "human"},
        "message": {"content": f"approve {row['id']} {row['digest'][:12]}"},
    }
    ordinary = [_asked(row["text"]), _answered(row["text"], no)]
    for answer in ordinary:
        answer.pop("timestamp", None)
    _transcript(cfg, "ordered", [typed, *ordinary])
    assert [(hit.channel, hit.answer) for hit in H.find_all(cfg, row)] == [
        ("typed", yes),
        ("transcript", no),
    ]
    assert H.attest(log, cfg, row["id"])[0]
    assert _state_row(log, row["id"])["outcome"] == "denied"


def test_a_timestamped_older_answer_does_not_outrank_a_newer_unknown_time_answer(
    log, cfg, monkeypatch
):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0]) / "mixed-times"
    cfg.approvals.transcript_dirs = [str(root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="custom",
                transcripts=SimpleNamespace(
                    none=False, root=(str(root),), session_db="", question_tool="project_ask"
                ),
            )
        ],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    native = _native_answer_rows(question, yes, no, "project_ask", "call_old")
    for entry in native:
        entry["timestamp"] = "2020-01-01T00:00:00Z"
    ordinary = [_asked(row["text"]), _answered(row["text"], no)]
    for entry in ordinary:
        entry.pop("timestamp", None)
    _transcript(cfg, "mixed-times", [*native, *ordinary])

    got_answer = H.find(cfg, row)
    assert got_answer is not None and got_answer.answer == no
    assert H.attest(log, cfg, row["id"])[0]
    assert _state_row(log, row["id"])["outcome"] == "denied"


def test_a_later_dated_answer_wins_over_an_earlier_untimed_answer(log, cfg, monkeypatch):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0]) / "mirror-times"
    cfg.approvals.transcript_dirs = [str(root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="custom",
                transcripts=SimpleNamespace(
                    none=False, root=(str(root),), session_db="", question_tool="project_ask"
                ),
            )
        ],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    ordinary = [_asked(row["text"]), _answered(row["text"], no)]
    for entry in ordinary:
        entry.pop("timestamp", None)
    native = _native_answer_rows(question, yes, no, "project_ask", "call_later")
    for entry in native:
        entry["timestamp"] = "2020-01-01T00:00:00Z"
    _transcript(cfg, "mirror", [*ordinary, *native])

    assert H.find(cfg, row).answer == yes
    assert H.attest(log, cfg, row["id"])[0]
    assert _state_row(log, row["id"])["outcome"] == "approved"


def test_one_pending_listing_memoizes_more_than_the_lru_capacity(log, cfg, monkeypatch):
    _file(log, cfg)
    _file(log, cfg, _canon(item="T2"))
    for i in range(65):
        _transcript(cfg, f"empty-{i}", [])
    reads = []
    original_read = os.open
    transcript_root = Path(cfg.approvals.transcript_dirs[0]).resolve()

    def counted_read(path, *args, **kwargs):
        candidate = Path(path)
        if candidate.suffix == ".jsonl" and candidate.resolve().is_relative_to(transcript_root):
            reads.append(str(path))
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", counted_read)
    H._answers_cached.cache_clear()
    H._typed_cached.cache_clear()

    results = H.attest_pending(log, cfg)

    assert len(results) == 2 and all(not result["ok"] for result in results)
    assert H._answers_cached.cache_info().misses == 65
    assert H._typed_cached.cache_info().misses == 65
    assert len(reads) == 65  # one content read per file, not two scans x 65 full hashes


def test_an_operation_named_typed_does_not_revoke_a_genuine_typed_answer(log, cfg, monkeypatch):
    row = _file(log, cfg)
    root = Path(cfg.approvals.transcript_dirs[0])
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="custom",
                transcripts=SimpleNamespace(
                    none=False, root=(str(root),), session_db="", question_tool="typed"
                ),
            )
        ],
    )
    _transcript(
        cfg,
        "typed-channel",
        [
            {
                "type": "user",
                "uuid": "person-1",
                "origin": {"kind": "human"},
                "timestamp": "2026-12-01T12:00:00Z",
                "message": {"content": f"approve {row['id']} {row['digest'][:12]}"},
            }
        ],
    )
    assert H.attest(log, cfg, row["id"])[0]
    answered = _state_row(log, row["id"])
    assert answered["via"] == "harness" and answered["proof"].startswith("typed:")
    assert H.verify(answered, cfg)
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["level"] == 2


def test_typed_request_id_and_verb_accept_their_documented_case_variants(log, cfg):
    row = _file(log, cfg)
    _transcript(
        cfg,
        "typed-case",
        [
            {
                "type": "user",
                "uuid": "person-case",
                "origin": {"kind": "human"},
                "timestamp": "2026-12-02T00:00:00Z",
                "message": {"content": f"deNY {row['id'].lower()} {row['digest'][:12].lower()}"},
            }
        ],
    )
    assert H.attest(log, cfg, row["id"])[0]
    assert _state_row(log, row["id"])["outcome"] == "denied"


def test_a_custom_native_answer_verifies_without_a_codex_filename(log, cfg, tmp_path, monkeypatch):
    row = _file(log, cfg)
    native_root = tmp_path / "custom-native"
    cfg.approvals.transcript_dirs = [
        "~ddflow-no-such-user/transcripts"
    ]  # actual file is descriptor-root only
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="custom",
                transcripts=SimpleNamespace(
                    none=False,
                    root=(str(native_root),),
                    session_db="",
                    question_tool="project_ask",
                ),
            )
        ],
    )
    question = H.payload(row, cfg)["questions"][0]["question"]
    yes, no = H.labels(row["id"])
    call_id = "call_custom"
    native_root.mkdir(parents=True)
    path = native_root / "session.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in _native_answer_rows(question, yes, no, "project_ask", call_id)
        )
        + "\n"
    )
    assert path.name == "session.jsonl"
    hit = H.find(cfg, row)
    assert hit is not None and hit.tool_use_id == f"project_ask:{call_id}:0"
    assert H.attest(log, cfg, row["id"])[0]
    answered = _state_row(log, row["id"])
    assert H.verify(answered, cfg)
    outside_root = tmp_path / "outside-sessions"
    outside_root.mkdir()
    outside_file = outside_root / "rollout-outside.jsonl"
    outside_file.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    outside = H.Attested(hit.tool_use_id, yes, hit.at, str(outside_file), channel="native")
    assert not H._proves(outside, hit.tool_use_id, cfg)


def test_malformed_json_object_rows_are_ignored(log, cfg):
    row = _file(log, cfg)
    path = _transcript(
        cfg,
        "malformed",
        [
            None,
            [],
            {"type": "user", "origin": {"kind": "human"}, "message": 5},
            {"type": "assistant", "message": 5},
        ],
    )
    assert H._answers_of(str(path), "") == ()
    assert H._typed_of(str(path)) == ()
    assert H.find(cfg, row) is None


def test_a_legacy_proof_does_not_invent_a_missing_operation_namespace(cfg, tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    hit = H.Attested(
        tool_use_id="request_user_input_async:call_missing:0",
        answer="Approve Q1",
        at="2026-10-23T10:00:00Z",
        file=str(root / "rollout-1.jsonl"),
        channel="native",
    )
    cfg.approvals.transcript_dirs = [str(root)]
    monkeypatch.setattr(
        H.harnessreg,
        "load_in",
        lambda project_root=None, directory=None: [
            SimpleNamespace(
                id="codex",
                transcripts=SimpleNamespace(
                    none=False, root=(str(root),), session_db="", question_tool=""
                ),
            )
        ],
    )

    assert not H._proves(hit, "codex:call_missing:0", cfg)


def test_later_cache_page_reads_cannot_escape_the_enforced_roots(tmp_path):
    from ddflow.services.approvals.harness import _cache

    permitted = tmp_path / "permitted"
    permitted.mkdir()
    outside = tmp_path / "outside.jsonl"
    outside.write_text("forbidden\n", encoding="utf-8")
    with _cache._page_snapshot((permitted,)):
        with pytest.raises(PermissionError):
            _cache._lines_cached(str(outside), 0, 0, 0, b"", None)


@pytest.mark.parametrize(
    ("earlier", "later"), [("a.jsonl", "b.jsonl"), ("z.jsonl", "a.jsonl"), ("a.jsonl", "z.jsonl")]
)
def test_an_older_untimed_row_does_not_hide_the_newer_dated_approval(
    monkeypatch, cfg, earlier, later
):
    answers = [
        H.Attested("old-deny", "deny", "", earlier, file_order=0),
        H.Attested("a-approve", "approve", "2026-12-01T00:00:00Z", earlier, file_order=0),
        H.Attested("b-approve", "approve", "2026-12-01T00:00:00Z", later, file_order=1),
    ]
    monkeypatch.setattr(H._core, "find_all", lambda config, row: answers)
    assert H.find(cfg, {}).tool_use_id == "b-approve"


def test_an_earlier_fully_undated_store_does_not_hide_the_ordered_winner(monkeypatch, cfg):
    answers = [
        H.Attested("old-file-deny", "deny", "", "z.jsonl", file_order=0),
        H.Attested("dated", "approve", "2026-12-01T00:00:00Z", "a.jsonl", file_order=1),
        H.Attested("latest", "approve", "", "a.jsonl", file_order=1),
    ]
    monkeypatch.setattr(H._core, "find_all", lambda config, row: answers)
    answer = H.find(cfg, {})
    assert answer is not None and answer.tool_use_id == "latest"


def test_find_all_attaches_discovery_indices_not_filename_order(monkeypatch, log, cfg):
    row = _file(log, cfg)
    files = [Path("z.jsonl"), Path("a.jsonl")]
    monkeypatch.setattr(H._transcript, "_files", lambda config, since: files)
    monkeypatch.setattr(
        H._transcript,
        "_scan_page",
        lambda config, path, ask, surfaced: [
            H.Attested(f"from-{path.stem}", H.labels(ask["id"])[0], "", str(path))
        ],
    )

    assert [(hit.file, hit.file_order) for hit in H.find_all(cfg, row)] == [
        ("z.jsonl", 0),
        ("a.jsonl", 1),
    ]


def test_supplied_decoded_lines_stay_out_of_the_file_read_cache(monkeypatch, tmp_path):
    path = tmp_path / "bounded.jsonl"
    path.write_text("one\ntwo\n", encoding="utf-8")
    cache = H._cache
    cache._lines_cached.cache_clear()
    reads = []
    real_read = cache.read_transcript_bytes

    def counted(candidate, roots):
        reads.append(str(candidate))
        return real_read(candidate, roots)

    monkeypatch.setattr(cache, "read_transcript_bytes", counted)
    with cache._page_snapshot((tmp_path,)):
        source = cache._read_content_source(str(path))
        assert cache._lines_cached(str(path), *source) == source[4]
        assert cache._lines_cached.cache_info().currsize == 0
        assert cache._lines_cached(str(path), *source[:4], None) == source[4]
        assert cache._lines_cached(str(path), *source[:4], None) == source[4]
    assert len(reads) == 2
    assert cache._lines_cached.cache_info().currsize == 1
    assert cache._lines_cached.cache_info().hits == 1


def test_disk_line_cache_keys_include_the_allowed_root_scope(tmp_path):
    path = tmp_path / "scoped.jsonl"
    path.write_text("bounded\n", encoding="utf-8")
    cache = H._cache
    cache._lines_cached.cache_clear()
    args = (str(path), 1, 1, 1, b"proof", None)
    with cache._page_snapshot((tmp_path,)):
        assert cache._lines_cached(*args) == ("bounded",)
    with cache._page_snapshot(()):
        with pytest.raises(PermissionError):
            cache._lines_cached(*args)
    with cache._page_snapshot((tmp_path,)):
        assert cache._lines_cached(*args) == ("bounded",)
    assert cache._lines_cached.cache_info().hits == 1


def test_per_root_mtime_order_survives_a_reader_error(monkeypatch, tmp_path):
    import os

    from ddflow.infra import docindex

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    files = []
    for root, count in ((first, 2), (second, 2)):
        for index in range(1, count + 1):
            candidate = root / f"{index}.jsonl"
            candidate.write_text("{}\n", encoding="utf-8")
            files.append(candidate)
    for path, stamp in zip(files, (30, 40, 10, 20), strict=True):
        os.utime(path, (stamp, stamp))
    original = Path.rglob

    def interrupted(root, pattern):
        if root == first:
            yield files[0]
            yield files[1]
            raise PermissionError("blocked after valid candidates")
        yield from original(root, pattern)

    monkeypatch.setattr(Path, "rglob", interrupted)
    assert docindex.transcript_files([first, second], 0) == [
        files[0],
        files[1],
        files[2],
        files[3],
    ]


def test_typed_evidence_cannot_claim_an_inflated_harness_level(log, cfg):
    row = _file(log, cfg)
    row["min_level"] = 4
    _transcript(
        cfg,
        "typed-level-claim",
        [
            {
                "type": "user",
                "uuid": "person-level-claim",
                "message": {
                    "role": "user",
                    "content": f"approve {row['id']} {row['digest'][:8]}",
                },
                "origin": {"kind": "human"},
            }
        ],
    )
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    answered = {**_state_row(log, row["id"]), "min_level": 4}
    assert answered["proof"].startswith("typed:")
    assert E.verified_level(answered, cfg) == 2
    assert not C._meets_assurance(answered, 2, cfg)
    forged = {**answered, "level": 4}
    assert E.verified_level(forged, cfg) == 1
    assert not C._meets_assurance(forged, E.verified_level(forged, cfg), cfg)
    cfg.approvals.accept_chat_for_t3 = True
    cfg.sources[H.KNOB_T3] = "local"
    assert C._meets_assurance(answered, E.verified_level(answered, cfg), cfg)
    assert E.verified_level(forged, cfg) == 1
    assert not C._meets_assurance(forged, E.verified_level(forged, cfg), cfg)


def test_tilde_resolution_uses_the_environment_port(tmp_path, monkeypatch):
    from ddflow.adapters import env as env_adapter

    injected = tmp_path / "port-home"
    monkeypatch.setattr(
        env_adapter,
        "DEFAULT",
        SimpleNamespace(
            get=lambda name, default=None: str(injected) if name == "HOME" else default
        ),
    )
    assert H._resolved("~/sessions") == injected / "sessions"


def test_the_window_choice_exemption_names_the_seconds_setting():
    source = Path(__file__).resolve().parents[1]
    text = (
        source / "docs/ddflow/constants-exemptions.d/ddflow.services.approvals.harness._core.toml"
    ).read_text()
    assert "'approvals.window_choice_s'" in text
    assert "'approvals.window_choice_hours'" not in text


def test_separately_answered_asks_keep_distinct_tool_ids(log, cfg):
    first = _file(log, cfg)
    second = _file(log, cfg, _canon(item="T2"))
    _transcript(cfg, "distinct-asks", _approved_row(first) + _approved_row(second))

    assert H.find(cfg, first).tool_use_id == f"U1-{first['id']}"
    assert H.find(cfg, second).tool_use_id == f"U1-{second['id']}"


def test_a_required_keyword_only_state_parameter_receives_unset_state(monkeypatch):
    def verified(row, cfg, *, state):
        return state is E.STATE_UNSET

    monkeypatch.setitem(E.LEVEL_VERIFIERS, "required-state", verified)
    assert E.verified_level({"via": "required-state", "level": 2}) == 2


def test_a_positional_only_state_parameter_keeps_the_legacy_call_shape(monkeypatch):
    calls = []

    def verified(row, cfg, state=None, /):
        calls.append((row, cfg))
        return True

    monkeypatch.setitem(E.LEVEL_VERIFIERS, "positional-state", verified)
    assert not E._accepts_state(verified)
    assert E.verified_level({"via": "positional-state", "level": 2}, state=object()) == 2
    assert len(calls) == 1


def test_a_var_keyword_verifier_receives_the_folded_state(monkeypatch):
    supplied = object()

    def verified(row, cfg, **kwargs):
        return kwargs.get("state") is supplied

    monkeypatch.setitem(E.LEVEL_VERIFIERS, "var-keyword-state", verified)
    assert E._accepts_state(verified)
    assert E.verified_level({"via": "var-keyword-state", "level": 2}, state=supplied) == 2


def _fifo_transcript_race(filename: str):
    path = Path(filename)
    path.write_text("{}\n", encoding="utf-8")
    raced = False

    def replace(candidate):
        nonlocal raced
        if not raced:
            raced = True
            candidate.unlink()
            os.mkfifo(candidate)
            return True
        return False

    with patch.object(Path, "is_file", replace):
        H._transcript.read_transcript_bytes(path, (path.parent,))


def test_nul_path_is_not_sqlite_evidence(tmp_path):
    from ddflow.infra.docindex import is_sqlite_file

    assert is_sqlite_file(tmp_path / "bad\x00store.db") is False


def test_a_real_sqlite_file_keeps_its_signature(tmp_path):
    from contextlib import closing

    from ddflow.infra.docindex import is_sqlite_file

    path = tmp_path / "real.db"
    with closing(sqlite3.connect(path)) as database:
        database.execute("CREATE TABLE part (id TEXT PRIMARY KEY)")
    assert is_sqlite_file(path) is True


def test_bounded_file_rotation_returns_no_evidence(tmp_path):
    with H._cache._page_snapshot((tmp_path,)):
        assert (
            H._cache._lines_cached(str(tmp_path / "missing.jsonl"), 1, 1, 1, b"proof", None) == ()
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO semantics are required")
def test_fifo_replacement_fails_closed_without_blocking(tmp_path):
    process = multiprocessing.get_context("fork").Process(
        target=_fifo_transcript_race, args=(str(tmp_path / "answer.jsonl"),)
    )
    process.start()
    process.join(0.75)
    try:
        assert not process.is_alive(), "The bounded FIFO probe hung during transcript read"
        assert process.exitcode == 1
    finally:
        if process.is_alive():
            process.terminate()
        process.join()
