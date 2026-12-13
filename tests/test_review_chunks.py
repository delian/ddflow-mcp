"""What a review sends, and what it says about what it could not review.

Each test is one filed bug, reproduced first against the unfixed code:

* B779270c994 -- a file larger than ``max_chunk_chars`` went out as a header-only chunk
  followed by its hunks, and reviewers reported "the new file has no content".
* Bbf41d8f07f -- git's hunk-header funcname guess (text after the closing ``@@``, often
  a line from ANOTHER block) reached the reviewer, which then cited it as the hunk's.
* Bd2332f8f2a -- a PARTIAL review named only the FIRST unreviewed chunk, and no files.
* B338a8bb598 -- a generation that outlived ``timeout_s`` read "unreachable: timed out",
  and a reply cut off at ``max_tokens`` mid-answer read "off contract".
* Bbeb0c7542f -- ``extra_rules`` had no caller and no config key.
* B9d8bd466c3 (part 1) -- nothing was printed while chunks were in flight.
* Bc6ec4fd40d / Bf0cccb8fb1 -- a 25-minute review did not renew the caller's lease.
"""

from __future__ import annotations

import importlib
import itertools
import json
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.infra.log import EventLog
from ddflow.services.review import (
    PARTIAL,
    UNAVAILABLE,
    Reviewer,
    load_reviewers,
    review,
    split_diff,
)


def _new_file(name: str, lines: int) -> str:
    body = "".join(f"+line {i} " + "x" * 40 + "\n" for i in range(lines))
    return (
        f"diff --git a/{name} b/{name}\nnew file mode 100644\nindex 0000000..1111111\n"
        f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1,{lines} @@\n" + body
    )


def _command_reviewer(tmp_path: Path, script: str, **kw) -> tuple[Reviewer, Path]:
    """A kind=command reviewer running ``script`` with the prompt on stdin; every prompt
    it was sent is appended to the returned file."""
    seen = tmp_path / "seen.txt"
    cli = tmp_path / "fake-reviewer"
    cli.write_text(f"#!/bin/sh\nin=$(cat)\nprintf '%s\\n=====\\n' \"$in\" >> '{seen}'\n{script}\n")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    kw.setdefault("hedge", 1)
    return Reviewer(name="fake", kind="command", command=str(cli), model="m", **kw), seen


# -- B779270c994 ----------------------------------------------------------------------


@pytest.mark.parametrize("lines", [120, 200, 400])
def test_a_file_larger_than_a_chunk_is_never_sent_as_its_header_alone(lines):
    diff = _new_file("new.py", lines)
    chunks = split_diff(diff, 5000)
    assert chunks, "nothing to review"
    for c in chunks:
        assert c.startswith("diff --git a/new.py"), "a chunk lost its file header"
        assert "\n@@ " in c, f"a chunk carries no hunk -- a header-only chunk: {c[-80:]!r}"


def test_hunks_of_a_large_file_are_split_and_each_keeps_the_header():
    hunks = "".join(
        f"@@ -{i * 10 + 1},2 +{i * 10 + 1},2 @@\n-old {i}\n+new {i} {'y' * 300}\n"
        for i in range(40)
    )
    diff = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n" + hunks
    chunks = split_diff(diff, 2000)
    assert len(chunks) > 1
    assert all(c.startswith("diff --git a/big.py") and "\n@@ " in c for c in chunks)
    # Every hunk is sent exactly once.
    sent = "".join(c.split("+++ b/big.py\n", 1)[1] for c in chunks)
    assert sent == hunks


def test_a_large_file_section_with_no_hunk_is_still_sent():
    renames = "".join(f"rename from old/{i}.py\nrename to new/{i}.py\n" for i in range(20))
    diff = "diff --git a/old.py b/new.py\nsimilarity index 100%\n" + renames + _new_file("n.py", 3)
    chunks = split_diff(diff, 200)
    assert any("rename from old/0.py" in c for c in chunks), "a hunkless section was dropped"


def test_a_single_large_file_is_split_into_sub_file_chunks():
    """DX-reviewer-chunk-truncation: a 12 KB new file is ONE hunk, which `split_diff` sent
    whole whatever the budget -- the reviewer then spent 64 000 reasoning tokens on it. A
    single hunk large than a chunk is split by line, each part keeping the file header and
    a recomputed ``@@`` range, so no chunk passes the budget."""
    diff = _new_file("big.py", 200)  # ~10 KB, one @@ -0,0 +1,200 @@ hunk
    chunks = split_diff(diff, 5000)
    assert len(chunks) > 1, "a single oversized hunk was not split"
    assert all(len(c) <= 5000 for c in chunks), [len(c) for c in chunks]
    for c in chunks:
        assert c.startswith("diff --git a/big.py"), f"lost its file header: {c[:60]!r}"
        assert "@@ -0,0 +" in c, f"no recomputed hunk range: {c[:140]!r}"


def test_a_split_single_file_keeps_every_added_line_once():
    """The split of one hunk must not drop or duplicate a line: the parts rejoin to the
    same added lines, under recomputed ``@@`` ranges that partition 1..N."""
    diff = _new_file("big.py", 200)
    sent = "".join(c.split("+++ b/big.py\n", 1)[1] for c in split_diff(diff, 5000))
    assert sum(1 for ln in sent.splitlines() if ln.startswith("+")) == 200


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ("diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n", "x.py"),
        # core.quotePath: a non-ASCII name is C-quoted on every line.
        (
            'diff --git "a/docs/\\303\\274ber.md" "b/docs/\\303\\274ber.md"\n'
            '--- "a/docs/\\303\\274ber.md"\n+++ "b/docs/\\303\\274ber.md"\n@@ -1 +1 @@\n',
            "docs/\u00fcber.md",
        ),
        # diff.noprefix
        ("diff --git x.py x.py\n--- x.py\n+++ x.py\n@@ -1 +1 @@\n", "x.py"),
        # a directory whose name ends in " b"
        ("diff --git a/x b/y.c b/x b/y.c\n--- a/x b/y.c\n+++ b/x b/y.c\n@@ -1 +1 @@\n", "x b/y.c"),
        # a rename names the NEW path
        (
            "diff --git a/old.py b/new.py\nsimilarity index 90%\nrename from old.py\n"
            "rename to new.py\n--- a/old.py\n+++ b/new.py\n@@ -1 +1 @@\n",
            "new.py",
        ),
        (
            "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n",
            "gone.py",
        ),
        ("diff --git a/a b/a\nold mode 100644\nnew mode 100755\n", "a"),
        # diff.noprefix with no ---/+++ lines (mode-only, binary): roborev 935
        ("diff --git x.py x.py\nold mode 100644\nnew mode 100755\n", "x.py"),
        ("diff --git logo.png logo.png\nBinary files logo.png and logo.png differ\n", "logo.png"),
        # a 100% copy has no ---/+++ lines either
        (
            "diff --git a/old.txt b/new.txt\nsimilarity index 100%\ncopy from old.txt\n"
            "copy to new.txt\n",
            "new.txt",
        ),
    ],
)
def test_a_chunk_names_its_files_however_git_prints_them(section, expected):
    from ddflow.services.review import chunk_files

    assert chunk_files(section) == [expected]


def test_a_failed_chunk_of_a_split_file_names_that_file(tmp_path):
    """Files are looked up per CHUNK, not per file of the diff: a large file split into
    several chunks, followed by other files, names the right file for the chunk lost."""
    rev, _ = _command_reviewer(
        tmp_path,
        "case \"$in\" in *HUNK7*) echo 'no verdict';; *) echo 'STATUS: NO FINDINGS';; esac",
        max_chunk_chars=3000,
    )
    hunks = "".join(
        f"@@ -{h * 50 + 1},1 +{h * 50 + 1},1 @@\n-old\n+HUNK{h} {'q' * 1000}\n" for h in range(10)
    )
    big = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n" + hunks
    res = review(rev, big + _three_files(bad=()), "i")
    assert res.chunks_total > 3, res.chunks_total
    assert [u["files"] for u in res.unreviewed] == [["big.py"]], res.unreviewed
    assert res.unreviewed[0]["chunk"] < res.chunks_total, "the lost chunk is big.py's, not last"


def test_a_retry_names_the_chunks_it_retries_not_its_part_numbers(monkeypatch):
    """critic: the retry races PARTS of the lost chunks; its tick indices are positions
    in that list, and were printed as if they were chunk numbers."""
    import ddflow.services.review as R

    calls: list[int] = []

    def race(rev, system, users, started, **kw):
        calls.append(len(users))
        if len(calls) == 1:  # first pass: chunk 3 of 3 runs out of budget
            return [("STATUS: NO FINDINGS", ""), ("STATUS: NO FINDINGS", ""), ("", R.TRUNCATED)]
        kw["on_tick"]([0])  # the retry's own index 0 is chunk 3
        return [("STATUS: NO FINDINGS", "")] * len(users)

    monkeypatch.setattr(R, "_race", race)
    lines: list[str] = []
    # each file is one chunk that halves (two lines): a chunk that does not split is not
    # retried at all (B-review-retry-exceeds-request-cut-and-truncates-2026-12-09)
    two_lines = "".join(
        f"diff --git a/f{n}.py b/f{n}.py\n--- a/f{n}.py\n+++ b/f{n}.py\n@@ -0,0 +1,2 @@\n"
        f"+a = {n}  # {'p' * 60}\n+b = {n}  # {'q' * 60}\n"
        for n in range(1, 4)
    )
    rev = Reviewer(name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300)
    R.review(rev, two_lines, "i", on_progress=lines.append)
    waiting = [line for line in lines if "waiting" in line]
    assert waiting and "on retry (3)" in waiting[0], lines
    retried = [line for line in lines if "on retry," in line]
    assert len(retried) == 1 and retried[0].startswith("  [r] chunk 3/3"), lines


# -- Bbf41d8f07f ----------------------------------------------------------------------


def test_hunk_header_context_never_reaches_the_reviewer(tmp_path):
    rev, seen = _command_reviewer(tmp_path, "echo 'STATUS: NO FINDINGS'")
    diff = (
        "diff --git a/companions.toml b/companions.toml\n--- a/companions.toml\n"
        "+++ b/companions.toml\n@@ -104,11 +106,12 @@ default = true\n"
        " [memory]\n-default = true\n+default = false\n"
    )
    res = review(rev, diff, "memory is off by default")
    assert res.chunks_reviewed == 1, res.reason
    prompt = seen.read_text()
    assert "@@ -104,11 +106,12 @@\n" in prompt, "the hunk header itself must still be sent"
    assert "@@ default = true" not in prompt, "git's funcname guess reached the reviewer"
    assert "+default = false" in prompt


# -- Bd2332f8f2a ----------------------------------------------------------------------


def _three_files(bad: tuple[int, ...]) -> str:
    return "".join(
        f"diff --git a/f{n}.py b/f{n}.py\n--- a/f{n}.py\n+++ b/f{n}.py\n@@ -0,0 +1 @@\n"
        f"+x = {n}  # {'BADCHUNK' if n in bad else 'ok'} {'p' * 60}\n"
        for n in range(1, 4)
    )


BAD_OFF_CONTRACT = (
    "case \"$in\" in *BADCHUNK*) echo 'I thought about it.';; *) echo 'STATUS: NO FINDINGS';; esac"
)


def test_every_unreviewed_chunk_is_named_with_its_files(tmp_path):
    rev, _ = _command_reviewer(tmp_path, BAD_OFF_CONTRACT, max_chunk_chars=150)
    res = review(rev, _three_files(bad=(2, 3)), "add three files")
    assert res.status == PARTIAL and res.chunks_total == 3 and res.chunks_reviewed == 1
    assert "chunk 2/3" in res.reason and "chunk 3/3" in res.reason, res.reason
    assert "f2.py" in res.reason and "f3.py" in res.reason, res.reason
    assert "f1.py" not in res.reason, "a reviewed chunk is listed as unreviewed"
    gaps = res.evidence()["unreviewed"]
    assert [g["chunk"] for g in gaps] == [2, 3]
    assert [g["files"] for g in gaps] == [["f2.py"], ["f3.py"]]
    assert all(g["reason"] for g in gaps)


def test_a_fully_reviewed_result_lists_nothing_unreviewed(tmp_path):
    rev, _ = _command_reviewer(tmp_path, BAD_OFF_CONTRACT, max_chunk_chars=150)
    res = review(rev, _three_files(bad=()), "add three files")
    assert res.chunks_reviewed == 3 and res.evidence()["unreviewed"] == []


# -- B338a8bb598 ----------------------------------------------------------------------


class _Slow:
    """An OpenAI-compatible endpoint that accepts the request and answers as told."""

    def __init__(self, delay: float, reply: dict) -> None:
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(delay)
                out = json.dumps(reply).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"


DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n"


def test_a_generation_that_outlives_the_timeout_is_not_called_unreachable():
    slow = _Slow(3, {"choices": [{"message": {"content": "STATUS: NO FINDINGS"}}]})
    try:
        res = review(
            Reviewer(name="f", base_url=slow.url, model="m", timeout_s=1, hedge=1), DIFF, "i"
        )
    finally:
        slow.server.shutdown()
    assert res.status == UNAVAILABLE
    assert "unreachable" not in res.reason, res.reason
    assert "did not converge" in res.reason.lower() and "timeout_s" in res.reason, res.reason


def test_a_dead_endpoint_is_still_unreachable():
    res = review(
        Reviewer(name="f", base_url="http://127.0.0.1:9/v1", model="m", timeout_s=2, hedge=1),
        DIFF,
        "i",
    )
    assert res.status == UNAVAILABLE and "unreachable" in res.reason, res.reason


CAPPED = {
    "openai": lambda text: {"choices": [{"message": {"content": text}, "finish_reason": "length"}]},
    "anthropic": lambda text: {
        "content": [{"type": "text", "text": text}],
        "stop_reason": "max_tokens",
    },
    "gemini": lambda text: {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "MAX_TOKENS"}]
    },
}


@pytest.mark.parametrize("kind", sorted(CAPPED))
@pytest.mark.parametrize(
    ("text", "reviewed"),
    [
        ("Let me reconsider the loop once more...", False),  # cut off: no verdict
        ("FINDING LOW a.py:1\nnit\n\nSTATUS: FINDINGS 1", True),  # a verdict AT the cap
    ],
)
def test_a_reply_at_the_token_cap_is_judged_by_its_verdict(monkeypatch, kind, text, reviewed):
    """Every backend: text at max_tokens with no STATUS block is TRUNCATED (not off
    contract); one that carries its verdict is a review. (Two reviewers read the guard
    `not parse(text)[1]` as inverted: parse returns (findings, on_contract).)"""
    monkeypatch.setenv("FAKE_KEY", "k")
    slow = _Slow(0, CAPPED[kind](text))
    try:
        rev = Reviewer(name="f", kind=kind, base_url=slow.url, model="m", hedge=1)
        rev.api_key_env = "FAKE_KEY"
        res = review(rev, DIFF, "i")
    finally:
        slow.server.shutdown()
    if reviewed:
        assert res.chunks_reviewed == 1 and len(res.findings) == 1, res.reason
    else:
        assert res.chunks_reviewed == 0 and "TRUNCATED" in res.reason, res.reason
        assert "OFF CONTRACT" not in res.reason


def test_a_reply_cut_off_at_max_tokens_is_truncated_not_off_contract():
    cut = {
        "choices": [
            {
                "message": {"content": "Let me reconsider the loop once more..."},
                "finish_reason": "length",
            }
        ],
        "usage": {"completion_tokens": 32000},
    }
    slow = _Slow(0, cut)
    try:
        res = review(Reviewer(name="f", base_url=slow.url, model="m", hedge=1), DIFF, "i")
    finally:
        slow.server.shutdown()
    assert res.status == UNAVAILABLE
    assert "OFF CONTRACT" not in res.reason, res.reason
    assert "TRUNCATED" in res.reason and "max_tokens" in res.reason, res.reason


# -- Bbeb0c7542f ----------------------------------------------------------------------


def test_extra_rules_reach_the_reviewers_system_prompt(tmp_path):
    rev, seen = _command_reviewer(
        tmp_path, "echo 'STATUS: NO FINDINGS'", extra_rules="NEVER-FLAG-VENDORED-CODE"
    )
    review(rev, DIFF, "i")
    prompt = seen.read_text()
    assert "Project-specific rules" in prompt and "NEVER-FLAG-VENDORED-CODE" in prompt


def test_extra_rules_load_from_the_reviewer_block(repo):
    (repo / ".ddflow").mkdir()
    (repo / ".ddflow" / "config.toml").write_text(
        '[[reviewer]]\nname = "r"\nbase_url = "http://x/v1"\nmodel = "m"\n'
        'extra_rules = """\nOnly report defects in ddflow/.\n"""\n'
    )
    (r,) = load_reviewers(repo)
    assert "Only report defects in ddflow/." in r.extra_rules


# -- api: progress (B9d8bd466c3 part 1) and the caller's lease (Bc6ec4fd40d, Bf0cccb8fb1) --


def _api_repo(repo: Path, tmp_path: Path, script: str) -> None:
    cli = tmp_path / "slow-reviewer"
    cli.write_text(f"#!/bin/sh\nin=$(cat)\n{script}\n")
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[lease]\nheartbeat_s = 1\n[worktree]\nenabled = false\n"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic"]\nhedge = 1\nmax_chunk_chars = 150\n'
    )
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")


SLOW_SECOND = "case \"$in\" in *SLOWCHUNK*) sleep 3.5;; esac\necho 'STATUS: NO FINDINGS'"


@pytest.mark.parametrize("slow_start", [0.0, 3.5], ids=["prompt-start", "slow-start"])
def test_review_renews_the_callers_lease_while_it_waits(repo, tmp_path, monkeypatch, slow_start):
    """The slow chunk answers only once it has SEEN two renewals made while it ran, so the
    check is a handshake and not a race with the host's load (B77a67a6187: a bound on the
    gap from the review's start to its first renewal measured setup time on a loaded host).
    The cadence bound itself is pinned on a fake clock by
    test_renewals_are_never_further_apart_than_the_heartbeat; here the wiring is."""
    import ddflow.api.review as api
    from ddflow.services import leases as L

    running, seen = tmp_path / "chunk-running", tmp_path / "renewed-twice"
    # bounded: 600 x 0.1 s, then it answers anyway and the count below fails the test
    _api_repo(
        repo,
        tmp_path,
        f'case "$in" in *SLOWCHUNK*) : > "{running}"; n=0\n'
        f'  while [ ! -e "{seen}" ] && [ $n -lt 600 ]; do sleep 0.1; n=$((n+1)); done\n'
        f'  rm -f "{running}";; esac\n'
        "echo 'STATUS: NO FINDINGS'",
    )
    run = importlib.import_module("ddflow.api.review.run")
    ticks_asked, log_started, lease_ticker = [], run._log_started, run._lease_ticker

    def slow_log_started(*a, **k):
        time.sleep(slow_start)  # the setup a loaded host takes before any reviewer runs
        return log_started(*a, **k)

    def ticker_spy(log, cfg, it, tick_s):
        ticks_asked.append(tick_s)
        return lease_ticker(log, cfg, it, tick_s)

    monkeypatch.setattr(run, "_log_started", slow_log_started)
    monkeypatch.setattr(run, "_lease_ticker", ticker_spy)
    run_cli(repo, "claim", "T1", agent="worker")
    (repo / "a.py").write_text("x = 1  # SLOWCHUNK\n")
    threads = []
    holders = []
    during = []
    real = L.renew

    def spy(*a, **k):
        threads.append(threading.current_thread())
        holders.append(a[2] if len(a) > 2 else k.get("holder"))
        in_chunk = running.exists()
        got = real(*a, **k)
        if in_chunk:
            during.append(got)
            if len(during) >= 2:
                seen.touch()
        return got

    monkeypatch.setattr(L, "renew", spy)

    def renewed_at() -> float:
        """The lease's newest heartbeat as this clone reads it: the local liveness file, which
        carries the renewals the log no longer records one by one (dd73e3245f)."""
        from ddflow.core.model import fold
        from ddflow.services.leaseclock import localize

        log = EventLog(repo, "reader")
        return (
            localize(fold(log.read_all(), strict=False), log, time.time())
            .items["T1"]
            .lease.renewed_at
        )

    claimed_at = renewed_at()
    out = api.review(repo, gate="critic", item="T1", agent="worker")
    assert out.data["outcome"] == "passed", out.reason
    # The renewals themselves are counted, not `lease.renewed` events: the log keeps one per
    # `[lease]` window (dd73e3245f), the rest live in the liveness file.
    assert len(during) >= 2, "nothing renewed the lease while the slow chunk was in flight"
    assert set(holders) == {"worker"}
    assert set(threads) == {threading.main_thread()}, "renewed from another thread"
    assert ticks_asked == [1], "the review did not tick at [lease].heartbeat_s"
    # and they took effect: the liveness moved on, by renewals a tick apart
    assert renewed_at() - claimed_at >= 2.0, "the renewals never extended the lease"


def test_renewals_are_never_further_apart_than_the_heartbeat(monkeypatch):
    """critic: a 0.9 x heartbeat threshold checked on 60 s ticks renewed up to a tick
    late (heartbeat 90 -> every 120 s)."""
    from types import SimpleNamespace

    import ddflow.api.review as api

    renewed: list[float] = []
    now = [1000.0]
    monkeypatch.setattr("time.time", lambda: now[0])
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "ddflow.services.leasekeep.keeper", lambda *_a: lambda: renewed.append(now[0])
    )
    for heartbeat in (60, 90, 150, 300, 301):
        renewed.clear()
        cfg = SimpleNamespace(lease=SimpleNamespace(heartbeat_s=heartbeat))
        it = SimpleNamespace(lease=SimpleNamespace(renewed_at=now[0]))
        tick_s = min(api.PROGRESS_EVERY_S, heartbeat)
        tick = api._lease_ticker(None, cfg, it, tick_s)
        start = now[0]
        for _ in range(40):
            now[0] += tick_s
            tick()
        beats = [start, *renewed]
        gaps = [b - a for a, b in itertools.pairwise(beats)]
        assert gaps and max(gaps) <= heartbeat, (heartbeat, gaps)


def test_a_bystanders_review_does_not_renew_a_lease_it_does_not_hold(repo, tmp_path):
    import ddflow.api.review as api

    _api_repo(repo, tmp_path, SLOW_SECOND)
    run_cli(repo, "claim", "T1", agent="worker")
    (repo / "a.py").write_text("x = 1  # SLOWCHUNK\n")
    before = sum(1 for e in EventLog(repo).read_all() if e.kind == "lease.renewed")
    api.review(repo, gate="critic", item="T1", agent="bystander")
    after = sum(1 for e in EventLog(repo).read_all() if e.kind == "lease.renewed")
    assert after == before, "a bystander's review renewed someone else's lease"
