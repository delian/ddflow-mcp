"""The durable per-lane input and output log (RS-lane-io-log).

A restart kills every lane and wipes /tmp; the lane's own log, kept in its durable work directory,
is what a restored or taking-over agent reads to see what the lane saw and said. Frames carry a
sequence number and a hash chain (a torn or edited log is detected), secrets are redacted before
they are written, and everything is bounded.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time

import pytest

from ddflow.config import Config
from ddflow.core.secret_shapes import session_secret_patterns
from ddflow.services import lane_driver as ld
from ddflow.services import lane_headless as lh
from ddflow.services import lane_iolog as IO
from ddflow.services import lane_iolog_view as V

KEY = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"  # shaped like a provider key
EXACT = "hunter2-not-a-shape-xyz"  # redacted only because the launcher injected it


def spec(tmp_path, **kw):
    base = {
        "lane": "lane-a",
        "dir": tmp_path / "work" / "lane-a",
        "max_bytes": 1 << 20,
        "max_segments": 3,
        "max_frame_chars": 400,
        "retention_days": 0,
        "patterns": tuple(session_secret_patterns(Config().session)),
        "secrets": (),
        "owner": "sess-1",
        "epoch": 1,
    }
    base.update(kw)
    return IO.Spec(**base)


def opened(tmp_path, **kw):
    log = IO.open_log(spec(tmp_path, **kw))
    assert not isinstance(log, IO.Refused), log
    return log


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def test_frames_carry_a_sequence_and_a_hash_chain(tmp_path):
    log = opened(tmp_path)
    log.frame("in", "prompt", "do the work")
    log.frame("out", "stdout", '{"type":"text"}')
    log.frame("out", "stderr", "warning")
    log.close()
    got = lines(tmp_path / "work" / "lane-a" / "io.jsonl")
    assert [f["seq"] for f in got] == [1, 2, 3]
    assert [f["dir"] for f in got] == ["in", "out", "out"]
    assert got[0]["prev"] == "" and got[1]["prev"] == got[0]["h"] and got[2]["prev"] == got[1]["h"]
    assert all(f["owner"] == "sess-1" and f["epoch"] == 1 and f["lane"] == "lane-a" for f in got)
    verdict = IO.verify(tmp_path / "work" / "lane-a")
    assert verdict.ok and verdict.frames == 3 and verdict.problems == ()


def test_a_torn_tail_is_detected_and_then_marked_not_hidden(tmp_path):
    log = opened(tmp_path)
    log.frame("out", "stdout", "one")
    log.close()
    path = tmp_path / "work" / "lane-a" / "io.jsonl"
    with path.open("a") as fh:
        fh.write('{"seq":2,"dir":"out","kind":"stdout","da')  # the writer died mid-frame
    verdict = IO.verify(path.parent)
    assert not verdict.ok
    assert [p.kind for p in verdict.problems] == ["torn_tail"]
    # the next writer cuts the torn bytes, records that it did, and the chain carries on
    again = opened(tmp_path)
    again.frame("out", "stdout", "two")
    again.close()
    verdict = IO.verify(path.parent)
    assert verdict.ok, verdict.problems
    kinds = [f["kind"] for f in lines(path)]
    assert kinds == ["stdout", "marker", "stdout"]
    marker = lines(path)[1]
    assert "torn" in marker["data"] and marker["seq"] == 2


def test_an_edited_frame_breaks_the_chain_at_that_frame(tmp_path):
    log = opened(tmp_path)
    for i in range(4):
        log.frame("out", "stdout", f"line {i}")
    log.close()
    path = tmp_path / "work" / "lane-a" / "io.jsonl"
    got = lines(path)
    got[1]["data"] = "line EDITED"
    path.write_text("".join(json.dumps(f, sort_keys=True) + "\n" for f in got))
    verdict = IO.verify(path.parent)
    assert not verdict.ok
    assert (verdict.problems[0].kind, verdict.problems[0].seq) == ("bad_hash", 2)


def test_a_removed_frame_is_a_gap(tmp_path):
    log = opened(tmp_path)
    for i in range(4):
        log.frame("out", "stdout", f"line {i}")
    log.close()
    path = tmp_path / "work" / "lane-a" / "io.jsonl"
    keep = path.read_text().splitlines()
    path.write_text("\n".join([keep[0], keep[2], keep[3]]) + "\n")
    verdict = IO.verify(path.parent)
    assert not verdict.ok
    assert verdict.problems[0].kind in ("gap", "bad_chain")
    assert verdict.problems[0].seq == 3


def test_a_planted_secret_is_redacted_before_it_is_written(tmp_path):
    log = opened(tmp_path, secrets=(EXACT,))
    log.frame("in", "prompt", f"use {KEY} and then {EXACT} please")
    log.frame("out", "stdout", f'{{"token":"{EXACT}"}}')
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert KEY not in raw and EXACT not in raw
    first = lines(tmp_path / "work" / "lane-a" / "io.jsonl")[0]
    assert first["red"] >= 2
    assert "REDACTED" in first["data"].upper()


def test_a_secret_split_across_two_chunks_is_still_redacted(tmp_path):
    log = opened(tmp_path)
    log.feed("out", "stderr", "key is " + KEY[:20])  # no newline yet: held back
    log.feed("out", "stderr", KEY[20:] + " done\n")
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert KEY not in raw and KEY[:20] not in raw
    assert "done" in raw


def test_a_long_line_is_cut_and_says_so(tmp_path):
    log = opened(tmp_path, max_frame_chars=100)
    log.frame("out", "stdout", "x" * 5000)
    log.close()
    (frame,) = lines(tmp_path / "work" / "lane-a" / "io.jsonl")
    assert len(frame["data"]) <= 100 and frame["cut"] > 0


def test_the_cap_rotates_and_the_oldest_goes_with_a_visible_marker(tmp_path):
    log = opened(tmp_path, max_bytes=2000, max_segments=3)
    for i in range(200):
        log.frame("out", "stdout", f"line {i} " + "y" * 60)
    log.close()
    folder = tmp_path / "work" / "lane-a"
    files = sorted(p.name for p in folder.glob("io*.jsonl"))
    assert len(files) <= 3 and "io.jsonl" in files
    assert sum(p.stat().st_size for p in folder.glob("io*.jsonl")) <= 3 * 2000 + 1000
    got = V.read(folder, tail=10_000)
    marks = [f for f in got.frames if f["kind"] == "truncated"]
    assert marks and "dropped" in marks[0]["data"]
    assert got.frames[-1]["seq"] > 190
    # the chain goes on across rotated files, and across the cut the oldest kept frame starts it
    assert IO.verify(folder).ok


def test_files_are_private(tmp_path):
    log = opened(tmp_path)
    log.frame("out", "stdout", "x")
    log.close()
    folder = tmp_path / "work" / "lane-a"
    assert stat.S_IMODE((folder / "io.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_symlinked_log_is_never_followed(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    (folder / "io.jsonl").symlink_to(victim)
    got = IO.open_log(spec(tmp_path))
    assert isinstance(got, IO.Refused) and "symlink" in got.reason
    assert victim.read_text() == "keep me\n"
    assert not IO.verify(folder).ok


def test_a_symlinked_directory_is_refused(tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "lane-a").symlink_to(real)
    got = IO.open_log(spec(tmp_path))
    assert isinstance(got, IO.Refused) and "symlink" in got.reason
    assert not list(real.iterdir())


def test_a_reader_returns_a_bounded_tail_and_filters(tmp_path):
    log = opened(tmp_path)
    for i in range(300):
        log.frame("out", "stdout" if i % 2 else "stderr", f"n{i}")
    log.frame("in", "prompt", "needle here")
    log.close()
    folder = tmp_path / "work" / "lane-a"
    got = V.read(folder, tail=5)
    assert [f["seq"] for f in got.frames] == [297, 298, 299, 300, 301]
    assert got.more > 0
    only = V.read(folder, tail=500, kinds=("stderr",))
    assert only.frames and all(f["kind"] == "stderr" for f in only.frames)
    since = V.read(folder, tail=500, since=295)
    assert next(f["seq"] for f in since.frames) == 296
    hit = V.read(folder, tail=500, grep="needle")
    assert [f["kind"] for f in hit.frames] == ["prompt"]


def test_the_render_stays_inside_its_token_budget(tmp_path):
    log = opened(tmp_path)
    log.frame("in", "prompt", "the assignment: " + "word " * 80)
    for i in range(500):
        log.frame("out", "stdout", f"output line {i} " + "z" * 100)
    log.close()
    folder = tmp_path / "work" / "lane-a"
    text = V.render(folder, "lane-a", tail=500, max_tokens=450, current_epoch=1)
    assert len(text) / 4 <= 450  # the estimate is chars / 4, with a little for the footer
    assert "assignment" in text  # the head of the assignment is kept
    assert "output line 499" in text  # and the newest frames
    assert "left out" in text  # what was dropped is counted
    assert str(folder / "io.jsonl") in text  # a pointer to the raw file


def test_a_lane_without_a_log_says_so(tmp_path):
    text = V.render(
        tmp_path / "work" / "nobody", "nobody", tail=10, max_tokens=300, current_epoch=0
    )
    assert "no io log" in text.lower() and "nobody" in text


def test_frames_of_a_fenced_owner_are_marked(tmp_path):
    first = opened(tmp_path, owner="old-session", epoch=1)
    first.frame("out", "stdout", "from the old owner")
    first.close()
    second = opened(tmp_path, owner="new-session", epoch=2)
    second.frame("out", "stdout", "from the new owner")
    second.close()
    folder = tmp_path / "work" / "lane-a"
    got = V.read(folder, tail=10, current_epoch=2)
    flags = {f["data"]: f.get("fenced", False) for f in got.frames}
    assert flags == {"from the old owner": True, "from the new owner": False}
    assert "fenced" in V.render(folder, "lane-a", tail=10, max_tokens=500, current_epoch=2)


def test_a_log_dir_listing_never_reads_past_its_read_bound(tmp_path):
    log = opened(tmp_path, max_bytes=1 << 20)
    for i in range(50):
        log.frame("out", "stdout", f"{i}" * 50)
    log.close()
    got = V.read(tmp_path / "work" / "lane-a", tail=1000, read_bytes=1000)
    assert got.frames and got.truncated  # older frames exist but the read stopped at its bound


def test_old_logs_of_other_lanes_are_pruned_by_retention(tmp_path):
    root = tmp_path / "work"
    old = root / "old-lane"
    old.mkdir(parents=True)
    f = old / "io.jsonl"
    f.write_text("{}\n")
    past = time.time() - 40 * 86400
    os.utime(f, (past, past))
    fresh = root / "fresh-lane"
    fresh.mkdir()
    (fresh / "io.jsonl").write_text("{}\n")
    got = IO.prune(root, retention_days=30, now=time.time())
    assert got == 1 and not f.exists() and (fresh / "io.jsonl").exists()
    assert IO.prune(root, retention_days=0, now=time.time()) == 0


# the headless driver feeds it ------------------------------------------------------------------


CHILD = """\
import sys
sys.stderr.write('warn: using %s\\n')
print('{"type": "text", "text": "hello"}')
print('line with the injected value %s')
sys.stdout.flush()
sys.stdin.read()
"""


def run_lane(argv, io_spec, **kw):
    driver = lh.ProcessHeadless()
    h = driver.start(
        ld.LaunchSpec(name="lane-a", argv=tuple(argv), pass_env=("PATH",), io_log=io_spec, **kw)
    )
    assert not isinstance(h, ld.Result), h
    list(driver.events(h))
    deadline = time.time() + 30
    while driver.status(h).state == "running" and time.time() < deadline:
        time.sleep(0.02)
    st = driver.status(h)
    driver.stop(h)
    return st


def test_the_headless_driver_logs_prompt_output_error_and_exit(tmp_path):
    io_spec = spec(tmp_path)
    script = tmp_path / "child.py"
    script.write_text(CHILD % (KEY, EXACT))
    argv = [sys.executable, str(script)]
    st = run_lane(
        argv,
        io_spec,
        prompt=f"assignment with {EXACT}",
        secret_env={"LANE_KEY": EXACT},
    )
    assert st.exit_code == 0
    folder = io_spec.dir
    raw = (folder / "io.jsonl").read_text()
    assert KEY not in raw and EXACT not in raw
    got = lines(folder / "io.jsonl")
    kinds = [(f["dir"], f["kind"]) for f in got]
    assert kinds[0] == ("meta", "start")
    assert ("in", "prompt") in kinds and ("out", "stdout") in kinds and ("out", "stderr") in kinds
    assert kinds[-1] == ("meta", "exit")
    assert "hello" in raw and "warn" in raw
    assert IO.verify(folder).ok


def test_a_launch_with_no_io_log_spec_writes_nothing(tmp_path):
    st = run_lane([sys.executable, "-c", "print('x')"], None)
    assert st.exit_code == 0
    assert not list(tmp_path.rglob("io*.jsonl")) and not (tmp_path / ".ddflow").exists()


def test_the_knobs_are_declared_and_default_on():
    cfg = Config()
    assert cfg.lane_io.enabled is True
    assert cfg.lane_io.max_bytes > 0 and cfg.lane_io.max_segments >= 1
    assert cfg.lane_io.retention_days == 30


def test_a_spec_for_a_lane_follows_the_knobs(tmp_path):
    cfg = Config()
    got = IO.spec_for(tmp_path, cfg, "lane-a", owner="s", epoch=3)
    assert isinstance(got, IO.Spec)
    assert got.dir == tmp_path / ".ddflow" / "local" / "work" / "lane-a"
    assert (got.owner, got.epoch, got.max_bytes) == ("s", 3, cfg.lane_io.max_bytes)
    cfg.lane_io.enabled = False
    assert IO.spec_for(tmp_path, cfg, "lane-a") is None


@pytest.mark.parametrize("name", ["../x", "a/b", "", "."])
def test_a_lane_name_that_is_a_path_gets_no_log(tmp_path, name):
    got = IO.spec_for(tmp_path, Config(), name)
    assert got is None or isinstance(got, IO.Refused)


def test_a_text_that_cannot_be_redacted_is_never_written_raw(tmp_path):
    log = opened(tmp_path, patterns=("(unclosed",))
    log.frame("out", "stdout", f"secret {KEY}")
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert KEY not in raw and "could not be redacted" in raw


# regressions found by review of the first round --------------------------------------------------


def test_a_secret_the_frame_cut_would_split_is_not_written_in_pieces(tmp_path):
    secret = "Zq9" * 24  # 72 characters, longer than half a 100-character frame
    log = opened(tmp_path, max_frame_chars=100, secrets=(secret,))
    log.feed("out", "stdout", "x" * 50 + secret + "x" * 30)
    log.flush()
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert secret[:12] not in raw and secret[-12:] not in raw
    assert "REDACTED" in raw


def test_an_unfinished_long_line_is_cut_at_a_space_when_one_is_near(tmp_path):
    log = opened(tmp_path, max_frame_chars=100)
    log.feed("out", "stdout", ("word " * 60).rstrip())  # 299 characters, no line end
    log.close()
    got = lines(tmp_path / "work" / "lane-a" / "io.jsonl")
    assert len(got) >= 2 and all(len(f["data"]) <= 100 for f in got)
    assert "".join(f["data"] for f in got).replace(" ", "") == "word" * 60


def test_a_failing_write_stops_the_log_and_never_raises(tmp_path, monkeypatch):
    from ddflow.adapters import fsio

    log = opened(tmp_path)
    log.frame("out", "stdout", "before")

    def boom(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fsio, "write_all", boom)
    assert log.frame("out", "stdout", "after") == 0
    assert "No space left" in log.failed
    log.feed("out", "stdout", "more\n")  # no exception, nothing written
    monkeypatch.undo()
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "before" in raw and "after" not in raw


def test_the_last_frame_is_found_when_the_window_starts_on_a_line(tmp_path):
    path = tmp_path / "f.jsonl"
    one, two = b'{"seq":1,"h":"a"}\n', b'{"seq":2,"h":"b"}\n'
    path.write_bytes(one + two)
    rows, left = IO.tail_rows(path, len(two))
    assert rows == [two.strip()] and left
    rows, left = IO.tail_rows(path, len(two) + 3)
    assert rows == [two.strip()] and left  # a part of the first line is dropped
    rows, left = IO.tail_rows(path, 10_000)
    assert rows == [one.strip(), two.strip()] and not left


def test_a_log_written_under_a_larger_frame_size_still_opens(tmp_path):
    big = opened(tmp_path, max_frame_chars=8192)
    big.frame("out", "stdout", "q" * 6000)
    big.close()
    small = opened(tmp_path, max_frame_chars=64)  # its window is smaller than the last frame
    small.frame("out", "stdout", "next")
    small.close()
    assert IO.verify(tmp_path / "work" / "lane-a").ok
    assert [f["seq"] for f in lines(tmp_path / "work" / "lane-a" / "io.jsonl")] == [1, 2]


def test_an_unopenable_log_keeps_its_torn_tail(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    path = folder / "io.jsonl"
    path.write_text('not a frame\n{"seq":1,"da')
    got = IO.open_log(spec(tmp_path))
    assert isinstance(got, IO.Refused) and "unreadable" in got.reason
    assert path.read_text().endswith('{"seq":1,"da')  # nothing was cut before the refusal


def test_a_folder_made_under_a_loose_umask_is_made_private(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    folder.chmod(0o755)
    opened(tmp_path).close()
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_an_anchor_inside_the_kept_range_whose_frame_is_gone_is_reported(tmp_path):
    log = opened(tmp_path)
    for i in range(6):
        log.frame("out", "stdout", f"l{i}")
    log.close()
    folder = tmp_path / "work" / "lane-a"
    good = {f["seq"]: f["h"] for f in lines(folder / "io.jsonl")}
    assert IO.verify(folder, anchors={3: good[3], 6: good[6]}).ok
    assert [p.kind for p in IO.verify(folder, anchors={3: "0" * 32}).problems] == [
        "anchor_mismatch"
    ]
    assert [p.kind for p in IO.verify(folder, anchors={9: "0" * 32}).problems] == ["anchor_ahead"]
    rows = (folder / "io.jsonl").read_text().splitlines()
    (folder / "io.jsonl").write_text("\n".join(rows[:2] + rows[3:]) + "\n")  # frame 3 removed
    kinds = [p.kind for p in IO.verify(folder, anchors={3: good[3]}).problems]
    assert "anchor_missing" in kinds


def test_a_walk_that_stopped_early_makes_no_claim_about_the_anchors(tmp_path):
    log = opened(tmp_path)
    for i in range(20):
        log.frame("out", "stdout", f"l{i}")
    log.close()
    got = IO.verify(tmp_path / "work" / "lane-a", read_bytes=200, anchors={20: "0" * 32})
    assert not got.ok and got.stopped
    assert [p.kind for p in got.problems] == ["oversized"]  # not a false anchor_ahead


def test_the_running_lane_anchors_its_head_every_interval(tmp_path, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(IO, "CLOCK", type("C", (), {"wall": staticmethod(lambda: clock["t"])}))
    log = opened(tmp_path)
    seen = []
    log.set_anchor(lambda seq, h: seen.append(seq), 60)
    log.frame("out", "stdout", "a")
    assert seen == []  # not yet one interval
    clock["t"] += 61
    log.frame("out", "stdout", "b")
    assert seen == [2]
    log.frame("out", "stdout", "c")
    assert seen == [2]
    log.set_anchor(lambda seq, h: seen.append(-1), 0)
    clock["t"] += 1000
    log.frame("out", "stdout", "d")
    assert seen == [2]  # 0 = only at the end
    log.close()


def test_a_broken_anchor_hook_does_not_stop_the_log(tmp_path, monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(IO, "CLOCK", type("C", (), {"wall": staticmethod(lambda: clock["t"])}))
    log = opened(tmp_path)

    def hook(seq, h):
        raise OSError("the committed log is read-only")

    log.set_anchor(hook, 1)
    clock["t"] += 5
    assert log.frame("out", "stdout", "still written") > 0
    log.close()


def test_the_exit_frame_follows_the_last_line_the_lane_printed(tmp_path):
    io_spec = spec(tmp_path)
    script = tmp_path / "burst.py"
    script.write_text("for i in range(400):\n    print('line', i)\nprint('the very last line')\n")
    run_lane([sys.executable, str(script)], io_spec)
    got = lines(io_spec.dir / "io.jsonl")
    assert got[-1]["kind"] == "exit"
    assert got[-2]["data"] == "the very last line"
    assert IO.verify(io_spec.dir).ok


def test_overlapping_injected_secrets_are_replaced_longest_first(tmp_path):
    long_one, short_one = "abcdef123456", "abcdef12"
    log = opened(tmp_path, secrets=(short_one, long_one))  # the shorter one is a prefix, and first
    log.frame("out", "stdout", f"value {long_one} end")
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "3456" not in raw and "abcdef" not in raw


def test_the_cut_moves_until_no_secret_straddles_it(tmp_path):
    a, b = "x" * 10, "y" * 95
    log = opened(tmp_path, max_frame_chars=100, secrets=(a, b))
    log.feed("out", "stdout", b + "." * (91 - len(b) + 0) + a + "z" * 40)
    log.flush()
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "xxxx" not in raw and "yyyy" not in raw


def test_an_empty_log_with_an_anchor_is_not_ok(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    (folder / "io.jsonl").write_text("")
    got = IO.verify(folder, anchors={4: "0" * 32})
    assert not got.ok and [p.kind for p in got.problems] == ["anchor_ahead"]
    assert IO.verify(folder).ok


def test_the_exit_frame_waits_for_the_readers_it_can_wait_for(tmp_path):
    from types import SimpleNamespace

    from ddflow.services import lane_headless as H

    joined = []
    log = opened(tmp_path)
    run = SimpleNamespace(
        iolog=log,
        threads=[
            SimpleNamespace(
                join=lambda timeout=None: joined.append(timeout), is_alive=lambda: False
            )
        ],
    )
    H._close_iolog(run, 0, "exited")
    assert joined == [2]
    assert [f["kind"] for f in lines(tmp_path / "work" / "lane-a" / "io.jsonl")] == ["exit"]


def test_each_line_of_a_multi_line_secret_is_redacted(tmp_path):
    key = "-----BEGIN KEY-----\nMIIBSgIBAQabcdef\n-----END KEY-----"
    log = opened(tmp_path, secrets=(key,))
    log.feed("out", "stdout", key + "\n")
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "MIIBSgIBAQabcdef" not in raw


def test_a_budget_smaller_than_the_header_is_cut_not_exceeded(tmp_path):
    log = opened(tmp_path)
    log.frame("out", "stdout", "x")
    log.close()
    text = V.render(tmp_path / "work" / "lane-a", "lane-a", tail=5, max_tokens=10, current_epoch=0)
    assert len(text) <= 40 and text.endswith("[cut to the token budget]")


def test_a_read_window_that_starts_on_a_frame_keeps_that_frame(tmp_path):
    log = opened(tmp_path)
    for i in range(3):
        log.frame("out", "stdout", f"n{i}")
    log.close()
    folder = tmp_path / "work" / "lane-a"
    last = (folder / "io.jsonl").read_bytes().splitlines(keepends=True)[-1]
    got = V.read(folder, tail=5, read_bytes=len(last))
    assert [f["data"] for f in got.frames] == ["n2"] and got.truncated


def test_overlapping_secrets_cannot_make_the_cut_oscillate(tmp_path):
    z, a = "abcdef123456", "34567890WXYZ"  # overlap: the second starts inside the first
    log = opened(tmp_path, max_frame_chars=64, secrets=(z, a))
    log.feed("out", "stdout", z[:8] + a + "." * 60)
    log.flush()
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "abcdef12" not in raw and "34567890" not in raw


def test_more_rotated_files_than_the_walk_limit_keeps_the_newest(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    for n in range(1, 9):
        (folder / f"io.{n}.jsonl").write_text("")
    (folder / "io.jsonl").write_text("")
    got = [p.name for p in IO.segment_paths(folder, limit=3)]
    assert got == [
        "io.3.jsonl",
        "io.2.jsonl",
        "io.1.jsonl",
        "io.jsonl",
    ]  # oldest first, the newest three


def test_a_torn_tail_after_a_frame_longer_than_the_window_is_still_cut(tmp_path):
    big = opened(tmp_path, max_frame_chars=8192)
    big.frame("out", "stdout", "q" * 6000)
    big.close()
    path = tmp_path / "work" / "lane-a" / "io.jsonl"
    with path.open("a") as fh:
        fh.write('{"seq":2,"da')
    small = opened(
        tmp_path, max_frame_chars=64
    )  # its window is smaller than the frame before the tear
    small.close()
    assert [f["kind"] for f in lines(path)] == ["stdout", "marker"]
    assert IO.verify(path.parent).ok


def test_a_four_character_injected_secret_is_redacted_by_value(tmp_path):
    log = opened(tmp_path, secrets=("1234", "ab"))
    log.frame("in", "prompt", "my PIN is 1234 and ab is kept")
    log.close()
    raw = (tmp_path / "work" / "lane-a" / "io.jsonl").read_text()
    assert "1234" not in raw and "ab is kept" in raw  # a 2-character value is not redacted by value


def test_a_secret_longer_than_a_frame_is_replaced_and_the_frame_stays_within_its_size(tmp_path):
    secret = "Qw8" * 34  # 102 characters, longer than a 64-character frame
    log = opened(tmp_path, max_frame_chars=64, secrets=(secret,))
    log.feed("out", "stdout", secret + "tail" * 40)
    log.flush()
    log.close()
    got = lines(tmp_path / "work" / "lane-a" / "io.jsonl")
    assert got and all(len(f["data"]) <= 64 for f in got)
    assert "Qw8Qw8" not in "".join(f["data"] for f in got)


def test_two_callers_ending_the_lane_write_one_exit_frame(tmp_path):
    import threading
    from types import SimpleNamespace

    from ddflow.services import lane_headless as H

    log = opened(tmp_path)
    log.frame("out", "stdout", "x")
    run = SimpleNamespace(iolog=log, threads=[])
    workers = [threading.Thread(target=H._close_iolog, args=(run, 0, "exited")) for _ in range(8)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    kinds = [f["kind"] for f in lines(tmp_path / "work" / "lane-a" / "io.jsonl")]
    assert kinds.count("exit") == 1 and kinds[-1] == "exit"


def test_a_folder_holding_only_an_empty_log_opens_at_seq_one(tmp_path):
    folder = tmp_path / "work" / "lane-a"
    folder.mkdir(parents=True)
    (folder / "io.jsonl").write_text("")
    log = opened(tmp_path)
    assert log.frame("out", "stdout", "first") == 1
    log.close()
    assert IO.verify(folder).ok


def test_open_log_honours_the_configured_read_bound(tmp_path):
    """bug_hunt: [lane_io] read_max_bytes was ignored by open_log (it read the default)."""
    big = opened(tmp_path, max_frame_chars=8192)
    big.frame("out", "stdout", "q" * 6000)
    big.close()
    folder = tmp_path / "work" / "lane-a"
    tight = IO.open_log(spec(tmp_path, max_frame_chars=64, read_max_bytes=1024))
    assert isinstance(tight, IO.Refused) and "no complete frame" in tight.reason
    roomy = IO.open_log(spec(tmp_path, max_frame_chars=64, read_max_bytes=1 << 20))
    assert not isinstance(roomy, IO.Refused)
    roomy.close()
    assert IO.verify(folder).ok
    cfg = Config()
    cfg.lane_io.read_max_bytes = 4096
    assert IO.spec_for(tmp_path, cfg, "lane-b").read_max_bytes == 4096
