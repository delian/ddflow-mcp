"""scripts/token_report.py: the interim transcript token report (TE-measure).

Fixture transcripts with known sums; aggregates only; unreadable input is UNAVAILABLE, never zero."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "token_report.py"
spec = importlib.util.spec_from_file_location("token_report", SCRIPT)
TR = importlib.util.module_from_spec(spec)
sys.modules["token_report"] = TR
spec.loader.exec_module(TR)

SECRET = "sk-SECRETSECRETSECRET"


def _ts(minute: int) -> str:
    return f"2026-10-23T10:{minute:02d}:00.000Z"


def _asst(mid, minute, *, tool=None, cmd=None, w5=0, w1=0, read=0, out=10, dup=False):
    content = [{"type": "text", "text": "hi"}]
    if tool:
        content.append(
            {"type": "tool_use", "id": "tu_" + mid, "name": tool, "input": {"command": cmd or ""}}
        )
    usage = {
        "input_tokens": 1,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": w5 + w1,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1},
        "output_tokens": 1 if dup else out,
    }
    return {
        "type": "assistant",
        "timestamp": _ts(minute),
        "message": {"id": mid, "content": content, "usage": usage},
    }


def _result(mid, minute, text):
    block = {"type": "tool_result", "tool_use_id": "tu_" + mid, "content": text}
    return {"type": "user", "timestamp": _ts(minute), "message": {"content": [block]}}


def _write(path, entries):
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


@pytest.fixture
def proj(tmp_path):
    lead = [
        _asst("m1", 0, tool="Bash", cmd="ls", w1=1000, read=0, out=100, dup=True),
        _asst("m1", 0, tool="Bash", cmd="ls", w1=1000, read=0, out=100),  # last streamed entry wins
        _result("m1", 1, "x" * 400),
        _asst("m2", 2, read=1000, out=10),
    ]
    _write(tmp_path / "lead.jsonl", lead)
    sub = tmp_path / "lead" / "subagents"
    sub.mkdir(parents=True)
    agent = [
        _asst("a1", 0, tool="Bash", cmd="sleep 20; echo " + SECRET, w5=100, out=0),
        _result("a1", 9, "ok"),
        _asst("a2", 10, read=100, w5=60000, out=0),  # gap 10 min after a poll: a rewrite
        _asst("a3", 11, read=60100, out=0),
        _asst(
            "a4", 12, tool="Bash", cmd="ddflow review x", read=60100, w5=70000, out=0
        ),  # gap 1 min: not a rewrite
        _asst("a5", 40, read=1, w5=80000, out=0),  # gap 28 min after review: a rewrite
    ]
    _write(sub / "agent-a.jsonl", agent)
    return tmp_path


def test_weights_and_split(proj):
    rep = TR.build_report(proj)
    lead, subs = rep["lead"], rep["subagents"]
    assert lead["calls"] == 2
    assert lead["read"] == 1000 and lead["write_1h"] == 1000 and lead["output"] == 110
    assert lead["units"] == pytest.approx(2 * 1 + 1000 * 0.1 + 1000 * 2 + 110 * 5)
    assert subs["agents"] == 1 and subs["calls"] == 5
    assert subs["write_5m"] == 100 + 60000 + 70000 + 80000
    assert 0.0 < rep["share"]["subagents"] < 1.0
    assert rep["share"]["lead"] + rep["share"]["subagents"] == pytest.approx(1.0)


def test_rewrites_by_preceding_tool(proj):
    rw = TR.build_report(proj)["rewrites"]
    assert rw["poll"]["events"] == 1 and rw["poll"]["tokens"] == 60000
    assert rw["review"]["events"] == 1 and rw["review"]["tokens"] == 80000
    assert sum(v["events"] for v in rw.values()) == 2
    assert rw["poll"]["avg_wait_min"] == 10.0 and rw["review"]["avg_wait_min"] == 28.0


def test_gap_and_size_are_knobs(proj):
    rw = TR.build_report(proj, gap_s=60 * 30)["rewrites"]
    assert sum(v["events"] for v in rw.values()) == 0
    rw = TR.build_report(proj, min_write=75000)["rewrites"]
    assert sum(v["events"] for v in rw.values()) == 1
    rep = TR.build_report(proj, weights={**TR.WEIGHTS, "output": 0})
    assert rep["lead"]["units"] == pytest.approx(2 + 100 + 2000)


def test_carry_share_classes(proj):
    carry = TR.build_report(proj)["carry"]
    assert carry["bash_result"]["added"] == 100  # 400 bytes / 4
    assert carry["bash_result"]["carry"] == 100 * 1  # one later call re-reads it
    assert sum(v["share_carry"] for v in carry.values()) == pytest.approx(1.0)


def test_window_filters_entries(proj):
    rep = TR.build_report(proj, since="2026-10-24")
    assert rep["lead"]["calls"] == 0 and rep["subagents"]["calls"] == 0


def test_no_transcript_text_in_output(proj):
    out = json.dumps(TR.build_report(proj)) + TR.render_text(TR.build_report(proj))
    assert (
        SECRET not in out
        and "sleep 20" not in out
        and "ddflow review x" not in out
        and "xxxx" not in out
        and "hi" not in out.replace("units", "")
    )


def test_unreadable_file_is_unavailable_not_zero(proj):
    bad = proj / "bad.jsonl"
    bad.write_bytes(b"\xff\xfe not json at all\n{broken\n")
    rep = TR.build_report(proj)
    assert rep["lead"]["calls"] == 2  # the good file still counts
    assert rep["unavailable"] and rep["unavailable"][0].startswith("bad")
    os.chmod(proj / "lead.jsonl", 0)
    if os.access(proj / "lead.jsonl", os.R_OK):
        pytest.skip("running as a user that ignores file modes")
    rep = TR.build_report(proj)
    assert any(u.startswith("lead") for u in rep["unavailable"])
    assert rep["lead"]["status"] == "UNAVAILABLE"


def test_missing_dir_cli_exit_2(tmp_path):
    r = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(tmp_path / "nope")], capture_output=True, text=True
    )
    assert r.returncode == 2 and "UNAVAILABLE" in r.stdout


def test_cli_json(proj):
    r = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(proj), "--json"], capture_output=True, text=True
    )
    assert r.returncode == 0
    assert json.loads(r.stdout)["schema"] == "token_report@1"


def test_one_hour_rewrite_units_use_1h_weight(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _write(
        sub / "agent-b.jsonl",
        [_asst("b1", 0, tool="Bash", cmd="sleep 9"), _asst("b2", 20, w1=100000)],
    )
    r = TR.build_report(tmp_path)["rewrites"]["poll"]
    assert r["tokens"] == 100000 and r["units"] == 200000


def test_empty_file_is_unavailable(tmp_path):
    (tmp_path / "lead.jsonl").write_text("\n\n")
    rep = TR.build_report(tmp_path)
    assert rep["unavailable"][0].startswith("lead")
    assert rep["unavailable"] and rep["lead"]["status"] == "UNAVAILABLE"
    assert TR.main([str(tmp_path)]) == 2


def test_unreadable_subagent_marks_subagents(proj):
    (proj / "lead" / "subagents" / "agent-z.jsonl").write_text("{broken\n")
    rep = TR.build_report(proj)
    assert rep["subagents"]["status"] == "PARTIAL" and rep["lead"]["status"] == "OK"
    (proj / "lead" / "subagents" / "agent-a.jsonl").unlink()
    assert TR.build_report(proj)["subagents"]["status"] == "UNAVAILABLE"


def test_restreamed_content_counted_once_and_lead_rewrites_excluded(tmp_path):
    big = [
        _asst("m1", 0, tool="Bash", cmd="ls", w1=60000),
        _asst("m1", 0, tool="Bash", cmd="ls", w1=60000),
        _result("m1", 1, "x" * 400),
        _asst("m2", 30, w1=60000),
    ]
    _write(tmp_path / "lead.jsonl", big)
    rep = TR.build_report(tmp_path)
    assert rep["carry"]["bash_command"]["added"] == len('{"command": "ls"}') // 4  # once, not twice
    assert rep["carry"]["bash_command"]["carry"] == rep["carry"]["bash_command"]["added"]
    assert sum(v["events"] for v in rep["rewrites"].values()) == 0


def test_dot_root_still_splits_subagents(proj, monkeypatch):
    monkeypatch.chdir(proj)
    rep = TR.build_report(".")
    assert rep["subagents"]["calls"] == 5 and rep["lead"]["calls"] == 2


# --- code navigation (NAV-baseline) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "command, kind",
    [
        ("grep -n foo ddflow/a.py", "code"),
        ("cd /x && sed -n 1,20p ddflow/a.py | head -5", "code"),
        ("git -C /x show abc:ddflow/a.py", "code"),
        ("ls ddflow; find . -name '*.py'", "code"),
        ("timeout 20 rg 'a|b; c' src", "code"),
        ("for f in a.py b.py; do cat $f; done", "code"),
        ("cat docs/guide/ci.md", "docs"),
        ("tail -5 /tmp/run/x.output", "output"),
        ("grep FAILED .ddflow/local/jobs/a.log", "output"),
        ("grep -n foo a.py 2>&1 | head -3", "code"),
        ("command ls src; env X=1 cat a.py >&2", "code"),
        ("n=$(wc -l $(git ls-files)) ; cat a.py || exit 1", "code"),
        ("timeout -s KILL 5 cat a.py", "code"),
        ("timeout --foreground 5 cat a.py", "code"),
        ("git --no-pager -C /x show abc:a.py", "code"),
        ("git grep needle -- docs/a.md", "docs"),
        ("cat<a.py", "code"),
        ("# first look\nls src\n  # then\ncat a.py", "code"),
        ("cat a.py 2>/dev/null >&1 | sort | uniq -c", "code"),
        ("grep -n 'a > b' a.py", "code"),
        ("cat <<'EOF-1'\ncat a.py\nEOF-1", ""),
        # what does something else as well is mixed, and what only does something else is none
        ("mkdir -p d && cat a.py", "mixed"),
        ("cat a.py; rm a.py", "mixed"),
        ("source v/bin/activate && cat a.py", "mixed"),
        ("cat a.py > b.py", ""),
        ("git show HEAD:a.py > /tmp/a.py", ""),
        ("cat a.py 2>err", "mixed"),
        ("cat a.sh | sh", "mixed"),
        ("grep -rl x src | xargs sed -i s/x/y/", "mixed"),
        ("cat a.py | tee b.py", "mixed"),
        ("cat a.py | sort -o b.py", "mixed"),
        ("cat a.py | /usr/bin/grep x", "code"),
        ("cat a.py > 1", ""),
        ("(cat a.py; cat b.py) > out", ""),
        ("<a.py cat", "code"),
        ("cat a.py # > out", "code"),
        ("grep '# x' a.py", "code"),
        ("timeout -vk 5 10 cat a.py", "code"),
        ("git grep -n TODO", "code"),
        ("git --git-dir /r/.git show abc:a.py", "code"),
        ("git grep -e needle -e b.py -- README.md", "docs"),
        ("grep -A 3 needle README.md", "docs"),
        ("echo x | grep -A 3 needle", ""),
        ("head -n 20", ""),
        ('x=$(cat a.py); echo "$x"', "mixed"),
        ("git show --output=p.diff abc:a.py", ""),
        ("grep ';' a.py", "code"),
        ("grep '>' a.py | head", "code"),
        ('grep "it\'s" a.py # > out', "code"),
        ("cat 'a\"b.py' # ; rm x", "code"),
        ("cat a.py;# note", "code"),
        ("cat a.py \\\n | head", "code"),
        ("cat a.py >/dev/null", ""),
        ("cat a.py 2>/dev/null", "code"),
        ("cat a.py &>/dev/null", ""),
        ("cat a.py 2 > out", ""),
        ("0<a.py cat", "code"),
        ("cat a.py; > out", "mixed"),
        ("cat a.py | (grep x) > out", ""),
        ("x=$(cat a.py); echo x", ""),
        ('x=$(cat a.py); x=1; echo "$x"', ""),
        ("echo $x; x=$(cat a.py)", ""),
        ("grep -n 123 README.md", "docs"),
        ("grep --regexp=x README.md", "docs"),
        ("grep -ex README.md", "docs"),
        ("sed -n p e.py", "code"),
        ("sed -bi s/x/y/ a.py", ""),
        ("sed -e 'w out.txt' a.py", "mixed"),
        ("sed -- 'w out.txt' a.py", "mixed"),
        ("sed 's/.*/id/e' a.py", "mixed"),
        ("sed '1e id' a.py", "mixed"),
        ("sed '/x/e uname' a.py", "mixed"),
        ("sed 's/x/e y/' a.py", "code"),
        ("cat <>a.py", "code"),
        ("cat a.py 1<>out", ""),
        ("cat a.py >&-", ""),
        ("cat a.py 1>&-", ""),
        ("cat a.py 2>&-", "code"),
        ("cat a.py; echo x >&-", "code"),
        ("grep -nefoo a.py", "code"),
        ("grep -anefoo a.py", "code"),
        ("grep -drecurse foo README.md", "docs"),
        # `<>` makes a file that is not there, unless it is the one that is shown
        ("cat a.py <> new.py", "mixed"),
        ("grep x <>a.py", "code"),
        ("echo x <> new.py; cat a.py", "mixed"),
        ("cat a.py | head <> new.py", "mixed"),
        # only what is a command of sed counts, not its words in a pattern or a text
        ("sed 's/;e/x/' a.py", "code"),
        ("sed 's/x/w and y/' a.py", "code"),
        ("sed '/;e x/p' a.py", "code"),
        ("sed 's|a;w b|c|g;s/x/;e/' a.py", "code"),
        ("sed 'y/we/ab/' a.py", "code"),
        ("sed '1a we said' a.py", "code"),
        ("sed -n '/a/,/b/{=;p}' a.py", "code"),
        ("sed -n '\\,w x,p' a.py", "code"),
        ('sed -n "${first},$end p" a.py', "code"),
        ("sed -f edit.sed a.py", "code"),
        ("sed --file=edit.sed a.py", "code"),
        ("ls <> new.py", "mixed"),
        ("sed -n '1,5p;6q' a.py", "code"),
        ("sed 's/a' a.py", "code"),
        ("sed '1!w out' a.py", "mixed"),
        ("sed '$!{p;w out\n}' a.py", "mixed"),
        ("sed 's/a/b/gw out' a.py", "mixed"),
        ("sed 's/;/;/;e id' a.py", "mixed"),
        ("sed '/a\\/b/,$ e id' a.py", "mixed"),
        ("grep -nefoo README.md", "docs"),
        ("sed -nep README.md", "docs"),
        ("grep -ne foo README.md", "docs"),
        ("cat a.py | sed '1e id'", "mixed"),
        ("cat a.py; echo ok > out", "mixed"),
        ('echo "$(cat a.py)" > out', ""),
        ("sed -n -e p -- -index.py", "code"),
        ("find . -fprintf out '%p'", ""),
        ("find . -okdir rm {} +", ""),
        ("fd --exec-batch rm", ""),
        ("find . -name '*.pyc' -delete", ""),
        ("find . -name '*.py' -exec rm {} +", ""),
        ('echo "$(cat a.py)"', "mixed"),
        ("x=$(grep foo a.py)", ""),
        ("cat a.py; pytest -q", "mixed"),
        ("pytest -q | tail -3", ""),
        ("ddflow show X | grep state", ""),
        ("sed -i s/a/b/ a.py", ""),
        ("cat > a.py <<'E'\ngrep foo a.py\nE", ""),
        ("python3 - <<'E'\nimport os\nE", ""),
        ("echo done", ""),
        ("echo 'it", ""),
        ("cat 'a.py", "mixed"),
    ],
)
def test_a_shell_command_is_navigation_by_what_it_reads(command, kind):
    """The first stage of a pipeline decides: `ddflow show X | grep` reads no file."""
    assert TR.look("Bash", {"command": command}).kind == kind


@pytest.mark.parametrize(
    "name, given, kind, whole",
    [
        ("Read", {"file_path": "/x/a.py"}, "code", True),
        ("Read", {"file_path": "/x/a.py", "offset": 5, "limit": 9}, "code", False),
        ("Read", {"file_path": "/x/a.md"}, "docs", False),
        ("Read", {"file_path": "/tmp/x/tasks/b.output"}, "output", False),
        ("Grep", {"pattern": "x", "path": "src"}, "code", False),
        ("Glob", {"pattern": "**/*.py"}, "code", False),
        ("Bash", {"command": "cat a.py"}, "code", True),
        ("Bash", {"command": "cat a.py | head"}, "code", False),
        ("Edit", {"file_path": "/x/a.py"}, "", False),
    ],
)
def test_the_tools_of_the_harness_too(name, given, kind, whole):
    got = TR.look(name, given)
    assert (got.kind, got.whole) == (kind, whole)


def test_a_mixed_command_counts_by_the_part_of_it_that_looks_at_code():
    given = {"command": "cd /x; cat a.py; grep foo b.py; pytest -q; cat notes.md"}
    got = TR.look("Bash", given)
    assert got.kind == "mixed" and got.part == 0.5
    assert TR.look("Bash", {"command": "cat a.py"}).part == 1


def _call(mid, minute, *, name="", given=None, new=0, read=0, out=0):
    content = (
        [{"type": "tool_use", "id": "tu_" + mid, "name": name, "input": given}] if name else []
    )
    usage = {"input_tokens": 0, "cache_read_input_tokens": read, "output_tokens": out}
    usage["cache_creation"] = {"ephemeral_5m_input_tokens": new, "ephemeral_1h_input_tokens": 0}
    message = {"id": mid, "content": content, "usage": usage}
    return {"type": "assistant", "timestamp": _ts(minute), "message": message}


def _nav_file(path, *, first="m", summary=False, day=None):
    """One code read of 400 tokens, paid once as new (1.25) and twice as old (0.1); then 1000 tokens of
    a test run, paid once as new."""
    read = {"file_path": "/x/a.py"}
    rows = [
        _call(first + "1", 0, name="Read", given=read, new=1000, out=10),
        _result(first + "1", 1, "x" * 1600),
        _call(first + "2", 2, name="Bash", given={"command": "pytest"}, new=500, read=1000),
        _result(first + "2", 3, "y" * 4000),
        _call(first + "3", 4, new=1006, read=1500),  # the 1000 tokens of the run and 6 of the call
        _call(first + "4", 5, new=0, read=2506),
    ]
    if summary:
        rows.insert(
            4,
            {
                "type": "user",
                "isCompactSummary": True,
                "timestamp": _ts(3),
                "message": {"content": "s"},
            },
        )
    _write(path, rows)


def _nav(root, **kw):
    return TR.build_report(root, **kw)["navigation"]


def test_navigation_is_charged_what_the_calls_paid_for_it(tmp_path):
    _nav_file(tmp_path / "lead.jsonl")
    lead = _nav(tmp_path)["lead"]
    code = lead["classes"]["code"]
    assert code["added"] == 400 and code["reads"] == 1
    asked = len(json.dumps({"file_path": "/x/a.py"})) / 4
    carried = (400 + asked) * (
        1.25 + 0.1 + 0.1
    ) + asked * 5  # new, old, old; and its words as output
    assert code["units"] == pytest.approx(carried, rel=0.02)
    total = TR.build_report(tmp_path)["lead"]["units"]
    assert code["share"] == pytest.approx(code["units"] / total)
    assert lead["share"] == code["share"], "the one number the stop rule asks for"
    assert lead["classes"]["code"]["whole"]["added"] == 400


def test_a_compaction_ends_what_was_carried(tmp_path):
    _nav_file(tmp_path / "a.jsonl", summary=True)
    kept, ended = tmp_path / "k", tmp_path / "e"
    kept.mkdir(), ended.mkdir()
    _nav_file(kept / "a.jsonl")
    (tmp_path / "a.jsonl").rename(ended / "a.jsonl")
    units = [_nav(d)["lead"]["classes"]["code"]["units"] for d in (kept, ended)]
    assert units[0] - units[1] == pytest.approx(400 * 0.2, rel=0.05)


def test_a_rewritten_cache_is_charged_to_what_it_holds(tmp_path):
    """After a long wait the whole context is written again: the old content pays for it too."""
    rows = [
        _call("m1", 0, name="Read", given={"file_path": "/x/a.py"}, new=1000),
        _result("m1", 1, "x" * 1600),
        _call("m2", 2, new=500, read=1000),
        _call("m3", 30, new=1500, read=0),
    ]
    _write(tmp_path / "lead.jsonl", rows)
    code = _nav(tmp_path)["lead"]["classes"]["code"]
    assert code["units"] == pytest.approx(400 * 2.5, rel=0.15)


def test_lead_and_subagents_are_apart_and_never_more_than_all(tmp_path):
    _nav_file(tmp_path / "lead.jsonl")
    sub = tmp_path / "lead" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl", first="s")
    (sub / "agent-1.meta.json").write_text(json.dumps({"agentType": "x-researcher"}))
    nav = _nav(tmp_path)
    assert nav["subagents"]["classes"]["code"]["added"] == 400
    for side in ("lead", "subagents"):
        parts = [c["share"] for c in nav[side]["classes"].values()]
        assert 0 < sum(parts) <= 1
    assert nav["share"] == pytest.approx(nav["lead"]["share"])
    assert nav["agent_types"]["explorer"]["agents"] == 1


def test_an_unchanged_file_read_again_is_counted_within_and_across_agents(tmp_path):
    def reads(first, *texts):
        rows = []
        for n, text in enumerate(texts):
            mid = f"{first}{n}"
            rows += [
                _call(mid, 2 * n, name="Read", given={"file_path": "/x/a.py"}, new=500),
                _result(mid, 2 * n + 1, text),
            ]
        return [*rows, _call(first + "z", 50, read=2000)]

    _write(tmp_path / "a.jsonl", reads("a", "x" * 400, "x" * 400, "changed" * 100))
    late = reads("b", "x" * 400)
    for row in late:
        row["timestamp"] = row["timestamp"].replace("T10", "T12")
    _write(tmp_path / "b.jsonl", late)
    again = _nav(tmp_path)["repeats"]
    assert again["same_agent"]["reads"] == 1 and again["same_agent"]["added"] == 100
    assert again["other_agent"]["reads"] == 1 and again["after_compaction"]["reads"] == 0


def test_what_is_read_again_after_a_compaction_is_counted_apart(tmp_path):
    read = {"file_path": "/x/a.py"}
    rows = [
        _call("m1", 0, name="Read", given=read, new=500),
        _result("m1", 1, "x" * 400),
        {
            "type": "user",
            "isCompactSummary": True,
            "timestamp": _ts(2),
            "message": {"content": "s"},
        },
        _call("m2", 3, name="Read", given=read, new=500),
        _result("m2", 4, "x" * 400),
        _call("m3", 5, new=500),
    ]
    _write(tmp_path / "a.jsonl", rows)
    again = _nav(tmp_path)["repeats"]
    assert again["after_compaction"]["reads"] == again["same_agent"]["reads"] == 1


def test_a_picture_is_not_counted_by_its_letters(tmp_path):
    shot = [{"type": "image", "source": {"type": "base64", "data": "A" * 400_000}}]
    rows = [
        _call("m1", 0, name="Read", given={"file_path": "/x/a.png"}, new=500),
        {"type": "user", "timestamp": _ts(1), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu_m1", "content": shot}]}},
        _call("m2", 2, new=2000, read=500),
    ]  # fmt: skip
    _write(tmp_path / "a.jsonl", rows)
    assert sum(c["added"] for c in _nav(tmp_path)["lead"]["classes"].values()) == TR.IMAGE_TOKENS


def test_navigation_prints_no_text_name_or_path(proj, tmp_path):
    d = tmp_path / "n"
    d.mkdir()
    _nav_file(d / "secret-stem.jsonl")
    sub = d / "secret-stem" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl", first="s")
    (sub / "agent-1.meta.json").write_text(json.dumps({"agentType": "secret-type"}))
    shown = TR.render_text(TR.build_report(d)).split("navigation")[1].split("top agents")[0]
    for text in (shown, json.dumps(_nav(d))):
        assert not [w for w in ("a.py", "/x/", "secret") if w in text]
    assert _nav(d)["agent_types"]["other"]["agents"] == 1


def test_an_unread_harness_and_an_unread_file_are_unavailable_and_never_zero(tmp_path):
    _nav_file(tmp_path / "lead.jsonl")
    (tmp_path / "bad.jsonl").write_text("not json\n")
    nav = _nav(tmp_path, harnesses={"other": tmp_path / "nowhere"})
    assert nav["lead"]["status"] == nav["status"] == "PARTIAL"
    assert nav["harnesses"] == {"other": "UNAVAILABLE"}
    empty = tmp_path / "none"
    empty.mkdir()
    nav = _nav(empty)
    assert nav["lead"]["status"] == nav["subagents"]["status"] == "UNAVAILABLE"
    assert nav["status"] == "UNAVAILABLE"
    assert nav["share"] is None and nav["lead"]["share"] is None
    assert "UNAVAILABLE" in TR.render_text(TR.build_report(empty)).split("navigation")[1]


def test_the_estimate_lies_between_the_two_bounds(tmp_path):
    given = {"command": "cat a.py; pytest -q"}
    rows = [
        _call("m1", 0, name="Bash", given=given, new=1000),
        _result("m1", 1, "x" * 4000),
        _call("m2", 2, name="Read", given={"file_path": "/x/a.py"}, new=1010, read=1000),
        _result("m2", 3, "x" * 4000),
        _call("m3", 4, new=1010, read=2010),
    ]
    _write(tmp_path / "a.jsonl", rows)
    nav = _nav(tmp_path)
    low, high = nav["share"], nav["share_with_mixed"]
    assert 0 < low < nav["share_estimate"] < high < 1
    assert nav["share_estimate"] == pytest.approx((low + high) / 2)


def test_a_call_that_paid_nothing_is_charged_nothing_and_loses_nothing(tmp_path):
    """A failed request leaves a message with no tokens: what was read waits for the next call."""
    _nav_file(tmp_path / "a.jsonl")
    before = _nav(tmp_path)["lead"]["classes"]["code"]["units"]
    rows = [json.loads(line) for line in (tmp_path / "a.jsonl").read_text().splitlines()]
    rows.insert(2, _call("failed", 1))
    _write(tmp_path / "a.jsonl", rows)
    after = _nav(tmp_path)["lead"]["classes"]["code"]
    assert after["added"] == 400 and after["units"] == pytest.approx(before, rel=0.01)


def _ids(path, *ids):
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for n, row in enumerate(rows):
        row["uuid"] = ids[n] if n < len(ids) else f"{path.stem}-{n}"
    _write(path, rows)


def test_only_a_transcript_that_one_other_holds_whole_is_a_copy(tmp_path):
    """Not one whose entries are spread over two others, and not one that says more than its calls."""
    for name, ids in (("a", "1 2 3 4 5 6"), ("b", "7 8 9 10 11 12"), ("c", "1 2 3 7 8 9")):
        _nav_file(tmp_path / f"{name}.jsonl", first=name)
        _ids(tmp_path / f"{name}.jsonl", *ids.split())
    assert TR.build_report(tmp_path)["copies"] == 0
    _nav_file(tmp_path / "d.jsonl", first="a")
    _ids(tmp_path / "d.jsonl", *"1 2 3 4 5 other".split())
    assert TR.build_report(tmp_path)["copies"] == 0


def test_a_copy_of_a_transcript_counts_once(tmp_path):
    """The harness can keep an agent's transcript in two folders: half of the 2059 files of this project
    were such copies, and every sum was twice what was spent."""
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl")
    once = TR.build_report(tmp_path)
    copy = tmp_path / "another" / "s" / "subagents"
    copy.mkdir(parents=True)
    _nav_file(copy / "agent-1.jsonl")
    (copy / "agent-1.meta.json").write_text(json.dumps({"agentType": "x-explorer"}))
    _nav_file(copy / "agent-2.jsonl", first="z")
    twice = TR.build_report(tmp_path)
    assert twice["copies"] == 1 and once["copies"] == 0
    assert twice["subagents"]["agents"] == 2
    assert twice["total_units"] == pytest.approx(2 * once["total_units"])
    assert twice["navigation"]["agent_types"]["explorer"]["agents"] == 1, "the copy that says more"
    assert "1 file(s)" in TR.render_text(twice)


def _growing(path, results: int, bytes_each: int, tokens_each: int):
    """An agent whose context grows by ``tokens_each`` for every result of ``bytes_each``."""
    rows, held = [], 1000
    for n in range(results):
        mid = f"g{n}"
        rows += [
            _call(
                mid,
                0,
                name="Read",
                given={"file_path": "/x/a.py"},
                new=tokens_each,
                read=held,
                out=7,
            ),
            _result(mid, 0, "x" * bytes_each),
        ]
        held += tokens_each + 7
    _write(path, [*rows, _call("end", 1, new=tokens_each, read=held)])


def test_the_size_of_a_token_is_measured_from_what_the_context_grew(tmp_path):
    """4 bytes was the guess; on this project's transcripts it is 2.4, and every share was too low."""
    _growing(tmp_path / "a.jsonl", TR.MIN_SAMPLES, 5000, 2000)
    nav = _nav(tmp_path)
    assert nav["bytes_per_token"] == pytest.approx(2.5) and nav["measured"] is True
    assert nav["classes"]["code"]["added"] == pytest.approx(TR.MIN_SAMPLES * 2000, rel=0.01)
    few = tmp_path / "few"
    few.mkdir()
    _growing(few / "a.jsonl", TR.MIN_SAMPLES - 1, 5000, 2000)
    nav = _nav(few)
    assert nav["bytes_per_token"] == TR.BYTES_PER_TOKEN and nav["measured"] is False


def test_the_words_of_several_calls_never_cost_more_than_the_answer_did(tmp_path):
    """Two looks in one answer were charged its whole output each."""
    given = {"file_path": "/x/" + "a" * 400 + ".py"}
    row = _call("m1", 0, name="Read", given=given, new=1000, out=100)
    second = {"type": "tool_use", "id": "tu_m1b", "name": "Read", "input": {**given, "limit": 5}}
    row["message"]["content"].append(second)
    _write(tmp_path / "a.jsonl", [row])
    assert _nav(tmp_path)["lead"]["classes"]["code"]["units"] == pytest.approx(100 * 5)


def test_an_agent_that_said_nothing_has_no_report_of_zero(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl")
    (sub / "agent-1.meta.json").write_text(json.dumps({"agentType": "explorer"}))
    assert _nav(tmp_path)["agent_types"]["explorer"]["report_tokens"] is None


def test_the_price_of_a_cache_read_is_a_flag(tmp_path):
    _nav_file(tmp_path / "a.jsonl")
    cmd = [sys.executable, "-I", str(SCRIPT), str(tmp_path), "--json"]
    both = [
        json.loads(subprocess.run([*cmd, *more], capture_output=True, text=True, check=True).stdout)
        for more in ([], ["--read-weight", "0.05"])
    ]
    assert both[1]["weights"]["read"] == 0.05 and both[1]["total_units"] < both[0]["total_units"]


def test_a_report_is_what_the_agent_said_and_not_what_it_thought(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    last = _call("m1", 0, new=1000, out=300)
    last["message"]["content"] = [
        {"type": "text", "text": "r" * 400},
        {"type": "thinking", "thinking": "t" * 4000},
    ]
    _write(sub / "agent-1.jsonl", [last])
    (sub / "agent-1.meta.json").write_text(json.dumps({"agentType": "explorer"}))
    assert _nav(tmp_path)["agent_types"]["explorer"]["report_tokens"] == 100


def test_a_transcript_with_nothing_in_the_window_is_no_agent_of_it(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl")
    assert TR.build_report(tmp_path, until="2026-10-23")["subagents"]["agents"] == 1
    assert TR.build_report(tmp_path, since="2026-10-24")["subagents"]["agents"] == 0


def test_the_task_an_agent_was_given_is_not_its_report(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    brief = {"type": "user", "timestamp": _ts(0), "message": {"content": "b" * 4000}}
    _write(sub / "agent-1.jsonl", [brief, _call("m1", 1, name="Write", given={"x": 1}, new=1000)])
    (sub / "agent-1.meta.json").write_text(json.dumps({"agentType": "explorer"}))
    assert _nav(tmp_path)["agent_types"]["explorer"]["report_tokens"] is None


def test_a_call_without_words_is_charged_nothing(tmp_path):
    row = _call("m1", 0, name="Read", given="", new=10, out=5)
    _write(tmp_path / "a.jsonl", [row])
    assert _nav(tmp_path)["lead"]["status"] == "OK"


def test_when_a_whole_side_cannot_be_read_there_is_no_figure_for_all(tmp_path):
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _nav_file(sub / "agent-1.jsonl")
    (tmp_path / "lead.jsonl").write_text("not json\n")
    nav = _nav(tmp_path)
    assert nav["share"] is None and nav["subagents"]["share"] > 0


@pytest.mark.parametrize("weight", ["-1", "nan", "inf"])
def test_a_price_that_is_none_is_refused(tmp_path, weight):
    cmd = [sys.executable, "-I", str(SCRIPT), str(tmp_path), f"--read-weight={weight}"]
    assert subprocess.run(cmd, capture_output=True, text=True).returncode == 2
