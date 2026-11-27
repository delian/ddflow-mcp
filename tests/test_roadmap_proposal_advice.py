"""B714725eb8f: the roadmap review's advice for an obsolete proposal named `ddflow proposal edit`, a command
that does not exist. A proposal is a record: `ddflow update RRP-<key> --set state=expired` expires it. The
printed advice and the guide name that, and the command does what the advice says."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli

from ddflow.api import defs as DEFS
from ddflow.core import defs as D
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.roadmap_review import proposals as PR

ROOT = Path(__file__).resolve().parents[1]


def test_the_advice_names_the_real_command():
    text = (ROOT / "ddflow/api/roadmap_obsolete.py").read_text(encoding="utf-8")
    assert "ddflow proposal edit" not in text
    assert "ddflow update RRP-{key} --set state=expired" in text


def test_the_advised_command_expires_a_proposal(repo):
    assert run_cli(repo, "init")[0] == 0
    DEFS.def_record_unchecked(repo, PR.KIND, "RRP-abc", {"title": "t", "state": "open"}, agent="a")
    code, out, err = run_cli(repo, "update", "RRP-abc", "--set", "state=expired")
    assert code == 0, err or out
    rec = fold(EventLog(repo, "r").read_all(), strict=False).defs[D.key(PR.KIND, "RRP-abc")]
    assert rec.fields["state"] == "expired"
    assert "abc" not in PR.open_keys(fold(EventLog(repo, "r").read_all(), strict=False))
