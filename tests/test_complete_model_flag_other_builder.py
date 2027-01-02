"""`complete --model X` names the author of THAT ITEM; the completer's own session keeps its
model (B-complete-model-flag-overwrites-completers-session).

A lane that completed another lane's item with `--model <that author>` had X written into its
own latest session, even an ended one, and was judged as author X from then on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from test_recover_forgets_author_model import _merged

from ddflow.api import lifecycle as LC
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import leases as L
from ddflow.surfaces.mcp import Server

OWN, THEIRS = "claude-sonnet-5-6", "deepseek-v4-pro"


def _landed(repo: Path) -> None:
    """T1 merged, its builder's lease ended: another lane may complete it."""
    _merged(repo, "T1", "src/T1/a.py")
    EventLog(repo, "worker").append("lease.released", "T1", {"holder": "worker"})


def _api(repo: Path) -> None:
    assert LC.complete(repo, "T1", agent="closer", model=THEIRS).exit != 0


def _shell(repo: Path) -> None:
    assert run_cli(repo, "--agent", "closer", "complete", "T1", "--model", THEIRS)[0] != 0


def _mcp(repo: Path) -> None:
    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_complete",
                "arguments": {"id": "T1", "model": THEIRS, "as_agent": "closer"},
            },
        }
    )
    assert "cannot complete" in json.dumps(reply)


@pytest.mark.parametrize("refused", [_api, _shell, _mcp], ids=["api", "shell", "mcp"])
def test_the_flag_names_the_items_author_and_leaves_the_completers_session(repo, refused):
    _landed(repo)
    log = EventLog(repo, "closer")
    log.append("session.started", "s1", {"model": OWN})
    log.append("session.ended", "s1", {})

    refused(repo)

    state = fold(EventLog(repo, "scanner").read_all(), strict=False)
    assert L.open_session_model(state, "closer") == OWN
    assert [s.model for s in state.sessions.values() if s.agent == "closer"] == [OWN]
    assert state.items["T1"].author_model == THEIRS


def test_a_completer_with_no_session_gets_none_from_the_flag(repo):
    _landed(repo)
    _api(repo)
    state = fold(EventLog(repo, "scanner").read_all(), strict=False)
    assert not [s for s in state.sessions.values() if s.agent == "closer"]


UNKNOWN = "the author's model is unknown"


def test_a_retry_without_the_flag_judges_the_author_the_item_names(repo):
    _landed(repo)
    _api(repo)
    again = LC.complete(repo, "T1", agent="closer")
    assert again.exit != 0 and UNKNOWN not in again.reason, again.reason


def test_a_retry_by_a_lane_of_another_family_is_asked_for_the_author(repo):
    """Neither the item's named author nor the completer's own model is taken by guess: judged
    by the completer's, a review of the author's own family would read as independent."""
    _landed(repo)
    _api(repo)
    EventLog(repo, "closer").append("session.started", "s1", {"model": OWN})
    again = LC.complete(repo, "T1", agent="closer")
    assert again.exit != 0 and UNKNOWN in again.reason, again.reason
