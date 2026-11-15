"""B4588f50270 (D-constellation-remote-redaction-2026-11-14): the committed log keeps a
constellation member's `remote` as typed, so an scp-style remote (git@host:path) round-trips;
e-mail-shaped text in every other field and every other kind is still masked."""

from __future__ import annotations

import pytest

import ddflow.api.constellation as CN
import ddflow.api.constellation_sync as CNS
import ddflow.api.defs as DEFS
import ddflow.core.outcome as O
from ddflow.core import redact as R

FILE = ".ddflow/constellation.toml"
SCP = "git@example.com:org/tests.git"
MAIL = "alice@example.com"


def _shards(repo) -> str:
    return "".join(p.read_text() for p in (repo / ".ddflow" / "events").glob("*.jsonl"))


def test_an_scp_remote_round_trips_through_the_committed_log(repo):
    out = CN.member_add(repo, name="tests", remote=SCP, role="consumer", agent="a")
    assert out.exit == O.OK, out.reason
    assert SCP in _shards(repo) and "[REDACTED:email]:org" not in _shards(repo)
    (repo / FILE).unlink()
    synced = CNS.member_sync(repo, agent="a")
    assert synced.exit == O.OK and synced.data["restored"] == ["default.tests"]
    assert synced.data["unrestorable"] == []
    assert SCP in (repo / FILE).read_text(encoding="utf-8")


def test_an_edit_and_a_listing_agree_with_the_unredacted_remote(repo):
    CN.member_add(repo, name="tests", remote=SCP, role="consumer", agent="a")
    assert CN.member_edit(repo, name="tests", trust="own", agent="a").exit == O.OK
    assert CN.member_list(repo, agent="a").data["out_of_step"] == []
    assert CNS.member_sync(repo, agent="a").exit == O.NOTHING


def test_an_e_mail_in_another_field_of_the_same_record_is_still_masked(repo):
    CN.member_add(repo, name="tests", remote=SCP, role="consumer", notes=f"ask {MAIL}", agent="a")
    shards = _shards(repo)
    assert SCP in shards and MAIL not in shards
    assert "[REDACTED:email]" in shards


def test_the_same_field_name_in_another_kind_is_still_masked(repo):
    out = DEFS.def_record_unchecked(
        repo, "doctype", "d1", {"remote": "bob@example.org:x.git", "title": "t"}, agent="a"
    )
    assert out.exit == O.OK, out.reason
    assert "bob@example.org" not in _shards(repo)


def test_the_exempt_fields_are_an_explicit_reviewed_list():
    # a later addition changes this assertion: it is reviewed here and documented with its why
    assert set(R.LOG_EXEMPT_DEF_FIELDS) == {("constellation_member", "remote")}
    assert all(why.strip() for why in R.LOG_EXEMPT_DEF_FIELDS.values())


@pytest.mark.parametrize("remote", ["https://bob:hunter2@example.com/x.git", "a b@example.com:x"])
def test_the_kind_still_refuses_a_credential_or_whitespace(repo, remote):
    assert CN.member_add(repo, name="tests", remote=remote, role="both", agent="a").exit != O.OK
