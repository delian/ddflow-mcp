"""B9b7680178f: `services/jobs.py` and the docs claimed that a setsid-launched detached job survives
a restarted remote-control service. It does not: setsid changes the session and process group, not
the cgroup, so a stop of the hosting unit (KillMode=control-group) and a stop of the user manager
kill it (verified 2026-11-21). The claim must not come back, and the honest statement must be there.

The guard works per SENTENCE (whitespace collapsed, so wrapped prose counts): a sentence that
pairs survive/outlive with a restart, in either order, must itself carry a limit (the scope, or a
negation) -- a limit in the next sentence does not excuse it.
"""

from __future__ import annotations

import re
from pathlib import Path

from ddflow.services import jobs as J

ROOT = Path(__file__).resolve().parents[1]
WRONG = "restarted remote-control service"
CLAIM = re.compile(r"(surviv|outliv)\w*.{0,100}restart|restart\w*.{0,100}(surviv|outliv)", re.I)
#: What makes a survival sentence honest: it names the scope, or says what does NOT survive.
LIMIT = re.compile(
    r"\bscope\b|\bnot\b|\bnor\b|\bno\b|\bnever\b|\bdies\b|\bkilled\b|\bkills?\b", re.I
)
#: Sentence ends: a full stop or semicolon before a space, a paragraph break, a list bullet.
_SPLIT = re.compile(r"(?<=[.])\s+|\s\*\s|\n\s*\n")


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def unqualified_claims(text: str) -> list[str]:
    """Sentences that pair survive/outlive with a restart and carry no limit of their own."""
    out = []
    for para in re.split(r"\n\s*\n", text):
        flat = " ".join(para.split())
        for sentence in _SPLIT.split(flat):
            if CLAIM.search(sentence) and not LIMIT.search(sentence):
                out.append(sentence.strip())
    return out


def test_the_detector_catches_the_claim_in_any_wording_and_spares_the_limit():
    bad = (
        "a setsid job survives a restart of the remote-control service",
        "a setsid job survives a service restart",
        "a restart of the service leaves the job surviving",
        "it must survive\na restart of the hosting unit",
        "The setsid job survives a restart of the remote-control service; its scope is the cgroup.",
    )
    for sentence in bad:
        # the last one is the reviewers' counter-example: "scope" in the SAME sentence is a limit by
        # this rule, so it is allowed; the others carry none
        found = unqualified_claims(sentence)
        assert bool(found) == ("scope" not in sentence), sentence
    good = (
        "A job in its own scope survives a restart of the hosting unit.",
        "A setsid job does not survive a restart of its unit.",
    )
    assert not [c for s in good for c in unqualified_claims(s)]
    # a limit in a LATER sentence does not excuse an unqualified one
    assert unqualified_claims(
        "A setsid job survives a restart. The unit does not survive a reboot."
    )


def test_the_jobs_module_states_the_limit_and_makes_no_unqualified_claim():
    doc = J.__doc__ or ""
    assert not unqualified_claims(doc), unqualified_claims(doc)
    flat = " ".join(doc.split())
    assert "exactly the event (a restarted remote-control service)" not in flat
    assert "NOT the cgroup" in flat and "user manager" in flat


def test_the_launcher_comment_says_setsid_does_not_leave_the_cgroup():
    assert "Neither leaves the CGROUP" in " ".join(_text("ddflow/services/jobs.py").split())


def test_no_user_facing_text_makes_an_unqualified_survival_claim():
    for rel in (
        "ddflow/services/jobs.py",
        "ddflow/api/jobs.py",
        "ddflow/surfaces/declared/memory.py",
        "docs/guide/workflow.md",
        "ddflow/templates/prompts/help/recovery.md",
    ):
        text = _text(rel)
        assert WRONG not in " ".join(text.split()), rel
        assert not unqualified_claims(text), (rel, unqualified_claims(text))


def test_the_guide_says_what_survives_what():
    guide = " ".join(_text("docs/guide/workflow.md").split())
    assert "What a detached job survives" in guide
    assert "stop of the user manager" in guide and "reboot" in guide
