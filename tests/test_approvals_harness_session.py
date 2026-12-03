"""Descriptor-owned SQLite session answers, overrides, and cross-channel ordering."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from approvals_harness_support import (
    _a_person,  # noqa: F401 -- autouse isolation fixture
    _answered,
    _asked,
    _canon,
    _file,
    _kilo_cfg,
    _kilo_db,
    _kilo_question,
    _kilo_text,
    _kilo_tool,
    _question,
    _state,
    _test_cfg,
)

from ddflow.core.handlers.asks import asks_of
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import harness as H
from ddflow.services.ask import engine as E


@pytest.fixture
def cfg(tmp_path):
    return _test_cfg(tmp_path)


def test_a_kilo_question_answer_attests_and_the_agent_spends_it(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    assert got["answered_by"] == "kilo:prt_1"  # descriptor/part provenance, not the DB filename
    assert E.verified_level(got, cfg) == 2
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_legacy_scan_uses_declared_path_not_a_basename_alias(tmp_path, monkeypatch):
    declared_file = tmp_path / "declared" / "answers.db"
    unrelated_file = tmp_path / "unrelated" / "answers.db"
    declared = H.harnessreg.TranscriptStore("alpha", str(declared_file), "question")
    monkeypatch.setattr(H.harnessreg, "session_stores", lambda root=None: (declared,))
    seen = []

    def scan(store, question, marker, since):
        seen.append(store.path)
        return []

    monkeypatch.setattr(H._session, "scan_session_store", scan)
    assert H.scan_kilo(unrelated_file, "Q42 proceed?", "Q42", 0.0) == []
    assert seen == [declared_file.resolve()]


def test_candidate_db_probe_uses_the_existing_read_only_adapter(cfg, tmp_path, monkeypatch):
    from contextlib import closing

    store = H._session._SessionStore("descriptor", tmp_path / "session.db", "question")
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("CREATE TABLE part (id TEXT)")
    monkeypatch.setattr(H._session, "_store_candidates", lambda *_: [store])

    def fail_direct_metadata_probe(path):
        raise AssertionError("candidate discovery bypassed the existing read-only adapter")

    monkeypatch.setattr(Path, "is_file", fail_direct_metadata_probe)
    assert H._session._session_stores(cfg) == [store]


def test_project_session_store_override_replaces_the_shipped_default(
    log, cfg, repo, tmp_path, monkeypatch
):
    """The factory resolves descriptor context, never the stale shipped path or a literal."""
    store = tmp_path / "override" / "kilo.db"
    stale = tmp_path / "home" / ".local" / "share" / "kilo" / "kilo.db"
    cfg.root = repo
    # A formerly configured shipped path must not be globalized over the project override.
    cfg.approvals.transcript_dirs = [str(stale)]
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], store)

    override = H.harnessreg.project_dir(repo) / "kilo.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    shipped = (H.harnessreg.HARNESS_DIR / "kilo.toml").read_text()
    override.write_text(
        shipped.replace('session_db = "~/.local/share/kilo/kilo.db"', f'session_db = "{store}"')
    )

    _kilo_db(cfg, [_kilo_question("an unrelated question", yes)], stale)
    reads = []
    real_rows = H.read_only_rows

    def recording_rows(path, *args, **kwargs):
        reads.append(Path(path))
        return real_rows(path, *args, **kwargs)

    monkeypatch.setattr(H._session, "read_only_rows", recording_rows)
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    assert reads == [store]


def test_configured_sqlite_fallback_requires_a_declared_store_filename(log, cfg, tmp_path):
    """An arbitrary SQLite file is not assigned another harness's storage semantics."""
    unproved_store = tmp_path / "unproved-name.db"
    cfg.approvals.transcript_dirs = [str(unproved_store)]
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], unproved_store)

    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)

    # Positive control: the SAME answer at the single declared checked filename is accepted.
    proved_store = tmp_path / "kilo.db"
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], proved_store)
    cfg.approvals.transcript_dirs = [str(proved_store)]
    assert H.attest(log, cfg, row["id"])[0]


def test_configured_alias_reads_only_the_declared_store(log, cfg, tmp_path, monkeypatch):
    """An alias needs no guessed semantics: the declared store itself supplies identity/path."""
    store = tmp_path / "actual-through-alias" / "kilo.db"
    alias = tmp_path / "session-alias" / "kilo.db"
    alias.parent.mkdir()
    alias.symlink_to(store)
    cfg.approvals.transcript_dirs = [str(alias)]
    # Only the configured alias can find this store; the shipped/declared path is absent.
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (
            H.harnessreg.TranscriptStore(
                "kilo", str(tmp_path / "missing-declared" / "kilo.db"), "question"
            ),
        ),
    )
    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)], store, basetemp=tmp_path)

    reads = []
    real_rows = H.read_only_rows

    def recording_rows(path, *args, **kwargs):
        reads.append(Path(path))
        return real_rows(path, *args, **kwargs)

    monkeypatch.setattr(H._session, "read_only_rows", recording_rows)
    assert H.attest(log, cfg, row["id"])[0]
    assert reads == [store]


def test_a_configured_declared_path_keeps_its_descriptor_owner(cfg, repo, tmp_path, monkeypatch):
    """A config entry equal to a declared path cannot make that exact store ambiguous."""
    override = tmp_path / "override" / "kilo.db"
    other = "~/other/kilo.db"
    cfg.root = repo
    cfg.approvals.transcript_dirs = [str(override)]
    _kilo_db(cfg, [], override)

    def stores(root=None):
        if root is None:
            return (
                H.harnessreg.TranscriptStore("kilo", "~/.local/share/kilo/kilo.db", "question"),
                H.harnessreg.TranscriptStore("other", other, "question"),
            )
        return (
            H.harnessreg.TranscriptStore("kilo", str(override), "question"),
            H.harnessreg.TranscriptStore("other", other, "question"),
        )

    monkeypatch.setattr(H.harnessreg, "session_stores", stores)
    assert H._session_stores(cfg) == [H._SessionStore("kilo", override, "question")]


@pytest.mark.parametrize("removed", [False, True], ids=["moved", "removed"])
def test_a_superseded_store_cannot_be_reassigned_to_another_harness(
    cfg, repo, tmp_path, monkeypatch, removed
):
    """A stale shipped path disappears with its overridden owner, not under a new namespace."""
    stale = tmp_path / "shipped-default" / "kilo.db"
    override = tmp_path / "override" / "kilo.db"
    other = "~/other/kilo.db"  # unchanged: fallback can consider only this other declaration
    cfg.root = repo
    cfg.approvals.transcript_dirs = [str(stale)]
    _kilo_db(cfg, [], stale)

    def stores(root=None):
        if root is None:
            return (
                H.harnessreg.TranscriptStore("kilo", str(stale), "question"),
                H.harnessreg.TranscriptStore("other", "~/other/kilo.db", "question"),
            )
        moved = (
            () if removed else (H.harnessreg.TranscriptStore("kilo", str(override), "question"),)
        )
        return (*moved, H.harnessreg.TranscriptStore("other", str(other), "question"))

    monkeypatch.setattr(H.harnessreg, "session_stores", stores)
    assert H._session_stores(cfg) == []


def test_an_ambiguous_declared_store_is_unavailable(cfg, tmp_path, monkeypatch):
    """Two harness identities for one SQLite path fail closed instead of borrowing a namespace."""
    store = tmp_path / "shared.db"
    _kilo_db(cfg, [], store)
    cfg.approvals.transcript_dirs = []
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (
            H.harnessreg.TranscriptStore("first", str(store), "question"),
            H.harnessreg.TranscriptStore("second", str(store), "question"),
        ),
    )

    assert H._session_stores(cfg) == []


def test_session_fixture_cannot_escape_the_temporary_test_root(cfg):
    # '/' is an existing non-database; no path or directory is created by the invalid call.
    with pytest.raises(AssertionError, match="isolated temporary path"):
        _kilo_db(cfg, [], Path("/"))


def test_session_fixture_respects_an_explicit_pytest_basetemp(cfg, tmp_path):
    cfg.approvals.transcript_dirs = [str(tmp_path / "different-config-root")]
    cfg.root = None
    cfg._test_root = tmp_path / "not-the-basetemp"
    basetemp = tmp_path / "local-basetemp"
    store = _kilo_db(cfg, [], basetemp / "chosen" / "kilo.db", basetemp=basetemp)
    assert store.is_file()


def test_session_fixture_redirects_home_relative_paths(tmp_path):
    expected = tmp_path / "home" / ".approval-transcripts" / "store.jsonl"
    assert Path("~/.approval-transcripts/store.jsonl").expanduser() == expected


def test_session_fixture_does_not_accept_project_root_as_a_sandbox(cfg, tmp_path):
    cfg.root = tmp_path
    cfg._test_root = None
    store = tmp_path / "ambient-project.db"
    cfg.approvals.transcript_dirs = [str(store)]
    with pytest.raises(AssertionError, match="explicit test root"):
        _kilo_db(cfg, [])
    assert not store.exists()


def test_fixture_root_is_not_inferred_from_configured_transcript_parent(cfg, tmp_path):
    cfg.approvals.transcript_dirs = [str(tmp_path / "nested" / "transcripts")]
    assert _kilo_db(cfg, [], tmp_path / "sibling.db").is_file()
    with pytest.raises(AssertionError, match="isolated temporary path"):
        _kilo_db(cfg, [], tmp_path.parent / "outside.root.db")


def test_a_kilo_deny_label_denies(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _, no = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], no)])
    assert H.attest(log, cfg, row["id"])[0]
    got = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert not got.ok and "denied" in got.message


def test_a_kilo_text_part_is_not_an_answer(log, cfg):
    """The agent's own word in Kilo is a text part, not a question tool part: never an answer."""
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_text(f"Approve {row['id']}")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_legacy_session_lookup_resolves_the_store_matching_each_called_path(
    cfg, tmp_path, monkeypatch
):
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    _kilo_db(cfg, [], first)
    _kilo_db(cfg, [], second)
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (
            H.harnessreg.TranscriptStore("first", str(first), "tool_a"),
            H.harnessreg.TranscriptStore("second", str(second), "tool_b"),
        ),
    )
    question = "Q42 proceed?"
    raw = json.dumps(_kilo_question(question, "yes")["data"])
    tools = []

    def rows(path, question_tool, *generation):
        tools.append(question_tool)
        return (("prt_1", 1000, raw),)

    monkeypatch.setattr(H._session, "_question_parts_cached", rows)
    hits = H.scan_kilo(second, question, "42", 0.0)
    assert [hit.tool_use_id for hit in hits] == ["second:prt_1"]
    assert tools == ["tool_b"]
    assert H._kilo_question_parts(str(second)) == (("prt_1", 1000, raw),)
    assert tools == ["tool_b", "tool_b"]
    assert H._session.KILO_TOOL == ""


def test_a_completed_session_answer_must_be_a_string():
    for answer in (None, 1, {"label": "yes"}):
        state = {
            "status": "completed",
            "input": {"questions": [{"question": "Q?"}]},
            "metadata": {"answers": [[answer]]},
        }
        assert H._session_answer(state, "Q?") == ""
    state["metadata"]["answers"] = [["yes"]]
    assert H._session_answer(state, "Q?") == "yes"


def test_a_changed_legacy_question_tool_is_a_new_cache_generation(cfg, tmp_path, monkeypatch):
    path = _kilo_db(cfg, [], tmp_path / "kilo.db")
    current = ["question"]
    tools = []

    def rows(queried_path, question_tool, *generation):
        tools.append(question_tool)
        return ((question_tool,),)

    monkeypatch.setattr(H._session, "_question_parts_cached", rows)
    monkeypatch.setattr(
        H.harnessreg,
        "session_stores",
        lambda root=None: (H.harnessreg.TranscriptStore("custom", str(path), current[0]),),
    )
    assert H._kilo_question_parts(str(path)) == (("question",),)
    current[0] = "other"
    assert H._kilo_question_parts(str(path)) == (("other",),)
    assert tools == ["question", "other"]


def test_legacy_query_uses_lazy_declared_tool_when_checked_filename_does_not_match(
    cfg, tmp_path, monkeypatch
):
    store = tmp_path / "answers.db"
    _kilo_db(cfg, [_kilo_question("q?", "yes")], store)
    declared = H.harnessreg.TranscriptStore(
        "custom", str(tmp_path / "declared" / "kilo.db"), "question"
    )
    monkeypatch.setattr(H.harnessreg, "session_stores", lambda root=None: (declared,))
    rows = H._kilo_question_parts(str(store))
    assert len(rows) == 1
    assert rows[0][0] == "prt_1"
    assert json.loads(rows[0][2])["state"]["status"] == "completed"


def test_a_kilo_uncompleted_question_is_not_an_answer(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(row["text"], H.labels(row["id"])[0], status="in_progress")])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_malformed_kilo_part_does_not_crash(log, cfg):
    """A malformed metadata shape degrades to WAITING, never raises."""
    row = _file(log, _kilo_cfg(cfg))
    bad = {
        "id": "prt_bad",
        "data": {
            "type": "tool",
            "tool": _kilo_tool(),
            "callID": "call_bad",
            "state": {
                "status": "completed",
                "input": {"questions": [{"question": row["text"]}]},
                "metadata": [["yes"]],
            },
        },
    }
    _kilo_db(cfg, [bad])
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)


def test_a_kilo_answer_to_another_request_cannot_be_replayed(log, cfg):
    first = _file(log, _kilo_cfg(cfg))
    _kilo_db(cfg, [_kilo_question(first["text"], H.labels(first["id"])[0])])
    second = _file(log, cfg, _canon(item="T2"))
    assert not H.attest(log, cfg, second["id"])[0]


def test_a_kilo_question_answer_never_satisfies_a_t3_verb(log, cfg):
    t3 = _file(log, _kilo_cfg(cfg), _canon(verb="config.reviewer_command", item="", target=""))
    _kilo_db(cfg, [_kilo_question(t3["text"], H.labels(t3["id"])[0])])
    ok, message = H.attest(log, cfg, t3["id"])
    assert not ok and "never approved over chat" in message


def test_a_kilo_answer_holds_only_while_the_part_is_there(log, cfg):
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    path = _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    assert H.attest(log, cfg, row["id"])[0]
    got = asks_of(_state(log))[row["id"]]
    assert E.verified_level(got, cfg) == 2
    path.unlink()  # the proof is gone (or never was)
    assert E.verified_level(got, cfg) == 1


def test_the_newest_answer_across_both_channels_wins(log, cfg):
    """The newest answer wins, regardless of which transcript channel held it."""
    root = Path(cfg.approvals.transcript_dirs[0]).parent
    kilo = root / "kilo.db"
    claude = root / "claude"
    cfg.approvals.transcript_dirs = [str(claude), str(kilo)]

    row = _file(log, cfg)
    yes, _ = H.labels(row["id"])

    con = sqlite3.connect(kilo)
    con.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
        "time_created INTEGER NOT NULL, data TEXT NOT NULL)"
    )
    part = _kilo_question(row["text"], yes)
    con.execute(
        "INSERT INTO part (id, session_id, time_created, data) VALUES (?, ?, ?, ?)",
        (part["id"], "ses_test", 1000, json.dumps(part["data"])),  # 1970: oldest
    )
    con.commit()
    con.close()

    cdir = claude / "slug"
    cdir.mkdir(parents=True)
    (cdir / "s1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in [_asked(row["text"]), _answered(row["text"], yes)]) + "\n"
    )
    assert H.find(cfg, row).tool_use_id == "U1"  # 2026-10-23 > 1970: the newer Claude answer

    later = [
        _asked(row["text"], uid="A2", tool_id="U2"),
        _answered(row["text"], "Deny " + row["id"], uid="A2", tool_id="U2"),
    ]
    for entry in later:
        entry.pop("timestamp", None)
    with (cdir / "s1.jsonl").open("a") as fh:
        for entry in later:
            fh.write(json.dumps(entry) + "\n")
    assert H.find(cfg, row).tool_use_id == "U2"  # undated later row > older SQLite approval

    con = sqlite3.connect(kilo)
    con.execute("UPDATE part SET time_created = ? WHERE id = ?", (9999999999999, part["id"]))
    con.commit()
    con.close()
    # The later undated row may be newer than the dated session answer: do not guess.
    assert H.find(cfg, row) is None

    with (cdir / "s1.jsonl").open("a", encoding="utf-8") as fh:
        for entry in [
            _asked(row["text"], uid="A3", tool_id="U3"),
            _answered(row["text"], "Deny " + row["id"], uid="A3", tool_id="U3"),
        ]:
            entry["timestamp"] = "2300-01-01T00:00:00Z"
            fh.write(json.dumps(entry) + "\n")
    assert H.find(cfg, row).tool_use_id == "U3"  # fully dated later answer > session answer


def test_an_answer_in_kilo_to_the_canonical_ask_is_auto_attested_to_approved(log, cfg):
    """The auto-attest loop flips a canonical answered Kilo question to approved."""
    row = _file(log, _kilo_cfg(cfg))
    yes, _ = H.labels(row["id"])
    _kilo_db(cfg, [_kilo_question(row["text"], yes)])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "approved" and got["via"] == "harness" and got["proof"] == "kilo:prt_1"
    spent = C.operator_gate(log, cfg, _canon(), approval_id=row["id"])
    assert spent.ok and spent.stamp["via"] == "harness" and spent.stamp["level"] == 2


def test_auto_attest_leaves_a_request_without_an_answer_pending(log, cfg):
    """Auto-attest waits, never invents: an unanswered request stays pending."""
    row = _file(log, _kilo_cfg(cfg))
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and not r["ok"] for r in results)
    assert asks_of(_state(log))[row["id"]]["state"] == "pending"


def test_a_free_text_question_answered_in_kilo_is_auto_attested(log, cfg):
    """A free-text answer to the canonical surfaced question is found and attested."""
    row = _question(log, _kilo_cfg(cfg))
    surfaced = H._surfaced_question(row)
    assert surfaced == f"{row['text']} [{row['id']}]"
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == E.ANSWERED_WORD and got["answer"] == "red"
    assert H.verify(got, cfg)


def test_a_multiple_choice_question_answered_in_kilo_is_auto_attested(log, cfg):
    """A selected option becomes the outcome and leaves the free-text answer empty."""
    row = _question(log, _kilo_cfg(cfg), options=("red", "blue"))
    surfaced = H._surfaced_question(row)
    _kilo_db(cfg, [_kilo_question(surfaced, "red")])
    results = H.attest_pending(log, cfg)
    assert any(r["id"] == row["id"] and r["ok"] for r in results)
    got = asks_of(_state(log))[row["id"]]
    assert got["outcome"] == "red" and got["answer"] == ""
    assert H.verify(got, cfg)


def test_session_cache_tracks_database_and_wal_generations(tmp_path):
    """A WAL commit is visible without changing the main database file's stat."""
    from ddflow.infra.docindex import read_only_rows

    path = tmp_path / "wal.db"
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE part (id TEXT, time_created INTEGER, data TEXT)")
    con.commit()
    store = H._SessionStore("fixture", path, "question")
    H._question_parts_cached.cache_clear()
    assert H._question_parts(store) == ()
    H._kilo_question_parts_cached.cache_clear()
    assert H._kilo_question_parts(str(path)) == ()
    before = H._session._stat_key(path)
    con.execute(
        "INSERT INTO part VALUES (?, ?, ?)",
        ("p1", 1, json.dumps(_kilo_question("q?", "yes")["data"])),
    )
    con.commit()
    assert H._session._stat_key(path) == before
    assert Path(f"{path}-wal").exists()
    assert len(read_only_rows(path, "SELECT id, time_created, data FROM part")) == 1
    assert len(H._question_parts(store)) == 1  # RED while the key names only the main DB stat
    assert len(H._kilo_question_parts(str(path))) == 1  # and the legacy adapter misses no WAL row
    con.close()
    H._question_parts_cached.cache_clear()
    H._kilo_question_parts_cached.cache_clear()


def test_a_transient_session_read_failure_is_retried_not_cached_empty(cfg, tmp_path, monkeypatch):
    question = "Q99 continue?"
    path = _kilo_db(cfg, [_kilo_question(question, "yes")])
    store = H._SessionStore("fixture", path, "question")
    original = H._session.read_only_rows
    calls = []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return None
        return original(*args, **kwargs)

    monkeypatch.setattr(H._session, "read_only_rows", flaky)
    assert H.scan_session_store(store, question, "99", 0.0) == []
    hits = H.scan_session_store(store, question, "99", 0.0)
    assert [hit.tool_use_id for hit in hits] == ["fixture:prt_1"]
    assert len(calls) == 2


def test_same_timestamp_session_answers_follow_sqlite_row_order(log, cfg):
    _kilo_cfg(cfg)
    row = _file(log, cfg)
    yes, no = H.labels(row["id"])
    import time as _time

    stamp = int(_time.time() * 1000) + 60_000
    question = H._surfaced_question(row)
    path = Path(cfg.approvals.transcript_dirs[0])
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE part (id TEXT PRIMARY KEY, time_created INTEGER, data TEXT NOT NULL)"
        )
        for pid, answer in [("z-older-approval", yes), ("a-later-denial", no)]:
            connection.execute(
                "INSERT INTO part (id, time_created, data) VALUES (?, ?, ?)",
                (pid, stamp, json.dumps(_kilo_question(question, answer)["data"])),
            )
    answers = H.scan_session_store(
        H._SessionStore("kilo", path, "question"), question, row["id"], 0
    )
    assert [answer.answer for answer in answers] == [yes, no]
    assert [answer.order for answer in answers] == [0, 1]
    selected = H.find(cfg, row)
    assert selected is not None and selected.answer == no


def test_conflicting_same_timestamp_session_answers_fail_closed_without_a_sequence(
    log, cfg, tmp_path
):
    import time as _time

    _kilo_cfg(cfg)
    path = Path(cfg.approvals.transcript_dirs[0])
    row = _file(log, cfg)
    yes, no = H.labels(row["id"])
    question = H._surfaced_question(row)
    stamp = int(_time.time() * 1000) + 60_000
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE part (id TEXT PRIMARY KEY, time_created INTEGER, data TEXT NOT NULL) WITHOUT ROWID"
        )
        for pid, answer in [("z-older-approval", yes), ("a-later-denial", no)]:
            connection.execute(
                "INSERT INTO part (id, time_created, data) VALUES (?, ?, ?)",
                (pid, stamp, json.dumps(_kilo_question(question, answer)["data"])),
            )
    selected = H.find(cfg, row)
    assert selected is None
    ok, message = H.attest(log, cfg, row["id"])
    assert not ok and message.startswith(H.WAITING)
    assert asks_of(_state(log))[row["id"]]["state"] == "pending"


def test_legacy_question_parts_retry_a_transient_read_error(cfg, monkeypatch):
    """The legacy tuple adapter records no negative result for a failed SQLite read."""
    path = _kilo_db(cfg, [_kilo_question("legacy retry Q?", "yes")])
    original = H._session.read_only_rows
    calls = []

    def retry_after_unlock(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return None
        return original(*args, **kwargs)

    H._kilo_question_parts_cached.cache_clear()
    monkeypatch.setattr(H._session, "read_only_rows", retry_after_unlock)
    assert H._kilo_question_parts(str(path)) == ()
    rows = H._kilo_question_parts(str(path))
    assert len(rows) == 1 and rows[0][0] == "prt_1"
    assert len(calls) == 2
    H._kilo_question_parts_cached.cache_clear()


def test_session_cache_is_bounded():
    """Stale generations cannot accumulate without limit in a long-lived process."""
    assert H._question_parts_cached.cache_info().maxsize == 32


def test_quoted_markers_survive_the_json_encoded_prefilter(monkeypatch):
    question = 'Choose "yes" or "no"'
    store = H._SessionStore("custom", Path("sessions.db"), "question")
    data = json.dumps(_kilo_question(question, "Approve Q1")["data"])
    monkeypatch.setattr(H._session, "_question_parts", lambda _store: ((0, 1000, data),))
    hits = H.scan_session_store(store, question, '"yes"', 0.0)
    assert [hit.answer for hit in hits] == ["Approve Q1"]
    assert [hit.tool_use_id for hit in hits] == ["custom:0"]
