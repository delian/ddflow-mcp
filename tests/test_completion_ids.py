"""Fast id completion: sqlite index, import-light, never an error. Synthetic fixtures."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from _work import child_work, lines_run, read_work, slow_clock  # noqa: E402

from ddflow import completion_fast as CF  # noqa: E402
from ddflow.services import completion_ids as CI  # noqa: E402


def _index(d: Path, name="index.db-aaaaaaaa", mtime=None) -> Path:
    (d / ".ddflow").mkdir(parents=True, exist_ok=True)
    p = d / ".ddflow" / name
    con = sqlite3.connect(p)
    con.executescript("""
    create table meta(k text, v text); insert into meta values('schema', '12');
    create table items(id text, kind text, title text, state text);
    create table bugs(id text, fixed_at text, invalid_at text);
    create table widgets(id text, status text);
    create table notes(note text);
    create virtual table notes_fts using fts5(note);
    """)
    con.executemany(
        "insert into items values(?,?,?,?)",
        [
            ("COMP-a", "task", "t", "open"),
            ("COMP-b", "task", "t", "done"),
            ("P-comp", "phase", "p", "open"),
            ("X_y", "task", "t", "open"),
            ("X%z", "task", "t", "open"),
            ("Xqq", "task", "t", "open"),
        ],
    )
    con.execute("insert into bugs values('B1',null,null)")
    con.execute("insert into bugs values('B2','t',null)")
    con.execute("insert into widgets values('W1','live')")
    con.commit()
    con.close()
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def test_prefix_by_kind_and_state(tmp_path):
    p = str(_index(tmp_path))
    assert CI.complete_ids("COMP", index=p) == ["COMP-a", "COMP-b"]
    assert CI.complete_ids("", "phase", index=p) == ["P-comp"]
    assert CI.complete_ids("COMP", "task", "done", index=p) == ["COMP-b"]
    assert CI.complete_ids("", "bug", "fixed", index=p) == ["B2"]
    assert CI.complete_ids("", "bugs", "open", index=p) == ["B1"]
    assert CI.phases("P", index=p) == ["P-comp"]


def test_new_kind_completes_without_a_list(tmp_path):
    p = str(_index(tmp_path))
    assert CI.complete_ids("W", "widgets", "live", index=p) == ["W1"]
    assert {"widgets", "bugs", "task", "phase"} <= set(CI.kinds(index=p))
    assert "items" not in CI.kinds(index=p)  # its rows are reached by their kind values
    assert "notes" not in CI.kinds(index=p) and "notes_fts" not in CI.kinds(index=p)
    assert {"live", "fixed", "open", "done"} <= set(CI.states(index=p))


def test_newest_index_wins_and_sidecars_ignored(tmp_path):
    old = _index(tmp_path, "index.db-aaaaaaaa", 1_000_000)
    new = _index(tmp_path, "index.db-bbbbbbbb", 2_000_000)
    new_con = sqlite3.connect(new)
    new_con.execute("delete from items where id like 'COMP%'")
    new_con.commit()
    new_con.close()
    os.utime(new, (2_000_000, 2_000_000))
    for side in ("-wal", "-shm", "-lock"):
        s = Path(str(new) + side)
        s.write_text("")
        os.utime(s, (3_000_000, 3_000_000))
    assert CI.newest_index(str(tmp_path / ".ddflow")) == str(new)
    assert CI.find_index(str(tmp_path)) == str(new)
    assert old != new


def test_missing_index_gives_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".ddflow").mkdir()
    assert CI.find_index(str(tmp_path)) is None
    assert CI.complete_ids("x", index=str(tmp_path / "nope")) == []
    assert not (tmp_path / "nope").exists()  # read-only open never creates a database
    assert CF.complete(["ids", "x"]) == []
    assert CF.complete([]) == [] and CF.complete(["bogus"]) == []


def test_corrupt_database_gives_nothing(tmp_path):
    p = tmp_path / "index.db-cccccccc"
    p.write_bytes(b"this is not sqlite" * 500)
    assert CI.complete_ids("", index=str(p)) == []
    assert CI.kinds(index=str(p)) == []


def test_locked_database_gives_nothing_fast(tmp_path, monkeypatch):
    monkeypatch.setenv(CI.LOCK_MS_ENV, "10")
    p = _index(tmp_path)
    con = sqlite3.connect(p, isolation_level=None)
    con.execute("pragma journal_mode=delete")
    con.execute("begin exclusive")
    waits = []

    class Lookup(sqlite3.Connection):
        def close(self):  # what sqlite would wait for the lock, asked of the lookup's connection
            waits.append(self.execute("pragma busy_timeout").fetchone()[0])
            super().close()

    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real(*a, **kw, factory=Lookup))
    assert CI.complete_ids("", index=str(p)) == []
    # 200 ms (the old, ignored-knob behaviour) would fail this, and so would a second attempt
    assert waits == [10]
    con.execute("rollback")
    con.close()


def test_wildcards_and_injection_are_literal(tmp_path):
    p = str(_index(tmp_path))
    assert CI.complete_ids("X_", index=p) == ["X_y"]
    assert CI.complete_ids("X%", index=p) == ["X%z"]
    assert CI.complete_ids("%", index=p) == []  # not a wildcard
    assert CI.complete_ids("\\", index=p) == []
    for evil in ("'; drop table items; --", "' or '1'='1", "a\x00b"):
        assert CI.complete_ids(evil, evil, evil, index=p) == []
    assert CI.complete_ids("COMP", index=p) == ["COMP-a", "COMP-b"]


def test_worktree_falls_back_to_primary_index(tmp_path):
    primary = tmp_path / "primary"
    _index(primary)
    (primary / ".git" / "worktrees" / "w").mkdir(parents=True)
    (primary / ".git" / "worktrees" / "w" / "commondir").write_text("../..\n")
    wt = tmp_path / "wt"
    (wt / ".ddflow").mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {primary}/.git/worktrees/w\n")
    sub = wt / "a" / "b"
    sub.mkdir(parents=True)
    assert CI.find_index(str(sub)) == str(primary / ".ddflow" / "index.db-aaaaaaaa")


def test_entry_prints_lines_and_exits_zero(tmp_path):
    _index(tmp_path)
    r = subprocess.run(
        [sys.executable, "-m", "ddflow.completion_fast", "ids", "--kind", "task", "COMP"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0 and r.stdout.split() == ["COMP-a", "COMP-b"], r.stderr


def _imports(code: str, tmp: Path) -> str:
    r = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=tmp,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        check=True,
    )
    return r.stdout


_PROBE = (
    "import sys, ddflow.completion_fast as m; "
    "print(' '.join(sorted(k for k in sys.modules if k.startswith('ddflow'))))"
)


def _heavy(mods: set[str]) -> list[str]:
    """The modules that break the import budget: anything of ddflow beyond the two light ones."""
    light = {
        "ddflow",
        "ddflow.completion_fast",
        "ddflow.services",
        "ddflow.services.completion_ids",
        # the guard of unreviewed code, which comes before everything else
        "ddflow.adapters",
        "ddflow.adapters.unreviewed",
        "ddflow.adapters.unreviewed_git",
        "ddflow.adapters.unreviewed_words",
    }
    return sorted(m for m in mods if m.startswith("ddflow") and m not in light)


def test_import_budget_no_heavy_modules(tmp_path):
    assert _heavy(set(_imports(_PROBE, tmp_path).split())) == []


def test_planted_slow_import_fails_the_budget(tmp_path):
    """The same check the budget test applies reports a heavy import planted in the path."""
    (tmp_path / "ddflow_slow.py").write_text("import ddflow.api\n")
    code = _PROBE.replace("import sys,", "import sys, ddflow_slow,")
    heavy = _heavy(set(_imports(code, tmp_path).split()))
    assert "ddflow.api" in heavy  # the budget test would fail on this


def test_lookup_latency_budget(tmp_path):
    """Import + lookup inside a fresh interpreter fit the budget (startup excluded), counted in
    lines executed (measured 2026-12-23: 7305) so a loaded full-suite run does not flake it
    (B92ee11db89, Bf9c6a254ee), and nothing in it waits."""
    _index(tmp_path)
    out = tmp_path / "work.json"
    cmd, env = child_work("ddflow.completion_fast", ["x", "ids", "COMP"], out)
    r = subprocess.run(
        cmd, cwd=tmp_path, env={**os.environ, **env}, capture_output=True, text=True, check=True
    )
    work = read_work(out)
    assert r.stdout.split() == ["COMP-a", "COMP-b"]
    assert work.lines < 15_000 and work.waits == []


def test_bad_arguments_print_nothing(tmp_path, monkeypatch):
    _index(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert CF.complete(["ids", "COMP"]) == ["COMP-a", "COMP-b"]
    assert CF.complete(["ids", "COMP", "--kind"]) == []
    assert CF.complete(["ids", "COMP", "COMP-b"]) == []
    assert CF.complete(["phases", "--kind", "bug"]) == []
    assert CF.complete(["kinds", "--state", "x"]) == []
    assert CF.complete(["ids", "--kind", "items"]) == []  # a multi-kind table is no kind


def test_irregular_plurals_and_lock_knob(tmp_path, monkeypatch):
    p = tmp_path / "index.db-dddddddd"
    con = sqlite3.connect(p)
    con.executescript(
        "create table meta(k text, v text); insert into meta values('schema', '12'); "
        "create table memories(id text); create table classes(id text);"
        "insert into memories values('mem-1'); insert into classes values('c1');"
    )
    con.commit()
    con.close()
    assert CI.complete_ids("", "memory", index=str(p)) == ["mem-1"]
    assert CI.complete_ids("", "class", index=str(p)) == ["c1"]
    assert CI.complete_ids("", "memories", index=str(p)) == ["mem-1"]
    monkeypatch.setenv(CI.LOCK_MS_ENV, "7")
    assert CI._lock_ms() == 7
    monkeypatch.setenv(CI.LOCK_MS_ENV, "junk")
    assert CI._lock_ms() == CI.LOCK_MS_DEFAULT


def test_in_process_lookup_meets_its_budget(tmp_path):
    p = str(_index(tmp_path))
    lines, got = lines_run(lambda: CI.complete_ids("COMP", index=p))
    assert got == ["COMP-a", "COMP-b"]
    assert lines < 400  # measured 2026-12-23: 181, far below a millisecond


def test_directory_named_like_an_index_is_not_chosen(tmp_path):
    good = _index(tmp_path, "index.db-aaaaaaaa", 1_000_000)
    (tmp_path / ".ddflow" / "index.db-ffffffff").mkdir()
    assert CI.newest_index(str(tmp_path / ".ddflow")) == str(good)


def test_a_slow_host_does_not_fail_the_lookup_budgets(tmp_path, monkeypatch):
    """Bf9c6a254ee: the budgets hold however long the host takes."""
    slow_clock(monkeypatch)
    for i, check in enumerate(
        (test_lookup_latency_budget, test_in_process_lookup_meets_its_budget)
    ):
        check(tmp_path / str(i))
    test_locked_database_gives_nothing_fast(tmp_path / "locked", monkeypatch)
