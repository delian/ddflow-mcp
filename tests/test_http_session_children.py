"""A malformed child row is a failure, never an empty child list (B-http-session-child-rows-dropped)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from test_lane_backend_http import URL, _cfg, _lane

from ddflow.adapters.fakes.env import FakeEnv
from ddflow.adapters.fakes.http import FakeHttpClient
from ddflow.api import lane_backend_http as LBH
from ddflow.core import outcome as O
from ddflow.services.lanes import http_session as HS


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": 42}],  # a non-string id
        ["c1"],  # a row that is not an object
        [{"id": ""}],  # an empty id would request the literal /session/{id}/children
        [{"id": "a/b"}],  # not a plain token
        [{"name": "no id"}],
        [{"id": "c1"}, None],  # one good row does not excuse a bad one
    ],
)
def test_child_ids_refuses_a_malformed_row(rows):
    with pytest.raises(ValueError):
        HS.child_ids(rows)


def test_child_ids_keeps_well_formed_rows():
    assert HS.child_ids([]) == []
    assert HS.child_ids([{"id": "c1"}, {"id": "c2", "title": "x"}]) == ["c1", "c2"]


def _be():
    client = FakeHttpClient()
    return LBH.HttpSessionBackend(client=client, env=FakeEnv({})), client


@pytest.mark.parametrize("verb", ["stop", "unblock", "status"])
def test_a_malformed_child_list_fails_the_verb_instead_of_reporting_zero(repo, verb):
    _lane(repo)
    _cfg(repo, http_url=URL)
    be, client = _be()
    client.when("GET", f"{URL}/session/status", body="{}")
    client.when("GET", f"{URL}/session/ses_oc1/children", body=json.dumps([{"id": 42}, "x"]))
    client.when("POST", f"{URL}/session/", prefix=True, body="true")
    got = getattr(be, verb)(repo, "L1", agent="L1")
    assert got.exit == O.FAIL, got
    assert "child" in got.reason
    assert "Aborted 0" not in repr(got)
