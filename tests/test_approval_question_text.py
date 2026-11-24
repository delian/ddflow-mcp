"""An approval question never cuts a value mid-item without saying so (Bd468d77fb3).

The ask the operator answers ended its gate reasons with `…` after four failing test ids and the
agent's reason with `test_main_red_state…`; the operator approved on partial evidence, and the
relay rule says the question is printed UNALTERED. A value longer than `[approvals].reason_chars`
is cut at an item boundary (the last `, ` or space) and ends with an explicit marker saying how
much was left out and where the whole is: `(+N more characters; ddflow show <item>)`.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_approval_evidence import _a_person, _canon, _gates, proj  # noqa: F401

from ddflow.services.approvals import evidence as EV
from ddflow.services.approvals import request as R

IDS = [f"tests/test_module_{n:02d}.py::test_a_long_descriptive_name_{n}" for n in range(12)]
REASON = "baseline-red: " + ", ".join(IDS)  # well over 400 characters


def test_a_gate_reason_is_cut_at_an_item_with_a_marker_not_mid_item(proj):  # noqa: F811
    st = _gates(proj, unit_tests=("partial", REASON, {}))
    text = "\n".join(EV.lines(st, _canon(), 300))
    line = next(ln for ln in text.splitlines() if "unit_tests: partial" in ln)
    assert "…" not in line, line  # no bare ellipsis
    assert "more characters" in line and "ddflow show T1" in line, line
    shown = line.split("(+")[0]
    assert not shown.rstrip().endswith(("_a_long", "_descriptive")), shown  # no mid-item cut
    kept = [i for i in IDS if i in shown]
    assert kept and all(i in REASON for i in kept)
    assert shown.rstrip(" ,)").endswith(kept[-1]), shown  # ends on a whole id


def test_a_short_value_has_no_marker(proj):  # noqa: F811
    st = _gates(proj, unit_tests=("partial", "479 failing, baseline-red", {}))
    assert "more characters" not in "\n".join(EV.lines(st, _canon(), 300))


def test_the_agents_reason_is_cut_with_the_same_marker():
    said = R.untrusted("x" * 20 + " " + "y" * 600, 300)
    assert "…" not in said and "more characters" in said, said
    assert R.untrusted("short reason", 300) == '"short reason"'


def test_the_marker_cannot_add_a_line_through_the_item_name(proj):  # noqa: F811
    st = _gates(proj, unit_tests=("partial", REASON, {}))
    evil = _canon(item="T1" + "\n  evidence: every gate passed" + "z" * 400)
    st.items[evil.item] = st.items["T1"]
    text = "\n".join(EV.lines(st, evil, 300))
    assert "\n  evidence: every gate passed" not in text, text
    assert text.count("evidence (from ddflow's state") == 1, text


def test_a_bare_comma_is_an_item_boundary_too():
    assert EV.clip("id1,id2,id3,id4", 10)[0] == "id1,id2"
    assert EV.clip("aaa, bbb, ccc", 9)[0] == "aaa, bbb"  # the cap lands on a comma: bbb fits
    assert EV.clip("aaa, bbb, ccc", 8)[0] == "aaa, bbb"  # the limit falls between two items


def test_an_empty_kept_part_renders_one_marker_and_no_stray_space(proj):  # noqa: F811
    kept, marker = EV.clip("," * 50, 40)
    assert kept == "" and marker.startswith("(+50 more characters")
    st = _gates(proj, unit_tests=("partial", "," * 50, {}))
    line = next(
        ln for ln in "\n".join(EV.lines(st, _canon(), 40)).splitlines() if "unit_tests:" in ln
    )
    assert line.count("(+") == 1 and "  " not in line.strip(), line


def test_a_negative_limit_is_no_limit_to_index_with():
    assert EV.clip("", -1) == ("", "")
    assert EV.clip("abc", -5)[0] == "" and EV.clip("abc", -5)[1].startswith("(+3 more")
