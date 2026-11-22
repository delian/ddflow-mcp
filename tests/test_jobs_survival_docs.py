"""B9b7680178f: `services/jobs.py` and the docs claimed that a setsid-launched detached job survives
a restarted remote-control service. It does not: setsid changes the session and process group, not
the cgroup, so a stop of the hosting unit (KillMode=control-group) and a stop of the user manager
kill it (verified 2026-11-21). The claim must not come back, and the honest statement must be there.
"""

from __future__ import annotations

import re
from pathlib import Path

from ddflow.services import jobs as J

ROOT = Path(__file__).resolve().parents[1]
WRONG = "restarted remote-control service"
#: Any wording of the claim, in either word order ("survives a service restart", "survives a restart
#: of the remote-control service"): survive/outlive and restart within one sentence.
CLAIM = re.compile(
    r"(surviv|outliv)\w*[^.\n]{0,100}restart|restart\w*[^.\n]{0,100}(surviv|outliv)", re.I
)
#: A sentence that states the limit (the scope, or what does NOT survive) is not the claim.
LIMIT = re.compile(r"scope|\bNOT\b|\bnot\b|\bnor\b|\bdies\b|\bkilled\b")


def _text(rel: str) -> str:
    return " ".join((ROOT / rel).read_text(encoding="utf-8").split())


def test_the_jobs_module_does_not_claim_a_setsid_job_survives_a_service_restart():
    doc = " ".join((J.__doc__ or "").split())
    assert "exactly the event (a restarted remote-control service)" not in doc
    for m in CLAIM.finditer(doc):
        assert LIMIT.search(doc[max(0, m.start() - 200) : m.end() + 200]), m.group(0)
    assert "cgroup" in doc and "NOT the cgroup" in doc
    assert "user manager" in doc


def test_the_launcher_comment_says_setsid_does_not_leave_the_cgroup():
    src = _text("ddflow/services/jobs.py")
    assert "Neither leaves the CGROUP" in src


def test_no_user_facing_text_says_a_job_outlives_a_restarted_service():
    for rel in (
        "ddflow/api/jobs.py",
        "ddflow/surfaces/declared/memory.py",
        "docs/guide/workflow.md",
    ):
        text = _text(rel)
        assert WRONG not in text, rel
        for m in CLAIM.finditer(text):
            window = text[max(0, m.start() - 200) : m.end() + 200]
            assert LIMIT.search(window), (rel, m.group(0))


def test_the_guide_says_what_survives_what():
    guide = _text("docs/guide/workflow.md")
    assert "What a detached job survives" in guide
    assert "stop of the user manager" in guide and "reboot" in guide
