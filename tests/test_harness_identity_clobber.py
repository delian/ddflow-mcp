"""`harness_identity.declare`: a second concurrent identify must not silently clobber a
live agent's record (Bf80dab81b4).

Two concurrent lanes in one checkout declare through a SHARED ancestor (the coordinator
their shells both descend from), so `_harness` hands both the SAME record key. ``declare``
used to `replace_text` over whatever was there, so the last writer won and every lane's
shell — reading the shared record — misattributed its leases and was later flagged
"RUNNING with no live lease". The fix refuses the overwrite instead of clobbering.
"""

from __future__ import annotations

from ddflow.infra import harness_identity as HI


def _shared_key(monkeypatch, key: str = "424242-99") -> None:
    """Both agents resolve to the SAME record key and it is still live."""
    monkeypatch.setattr(HI, "_harness", lambda pid: [key])
    monkeypatch.setattr(HI, "_gone", lambda key: False)


def test_a_second_declare_on_a_shared_key_does_not_clobber_a_live_agent(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "buglane1") == ""
    assert HI._read(key_file)[0] == "buglane1"

    # A different agent declaring on the same shared key reports why it was NOT recorded,
    # instead of silently overwriting the live agent's record.
    refused = HI.declare(repo, "buglane2")
    assert refused
    assert "buglane1" in refused
    assert HI._read(key_file)[0] == "buglane1"


def test_the_same_agent_may_redeclare_its_own_record(repo, monkeypatch):
    _shared_key(monkeypatch)

    assert HI.declare(repo, "buglane1") == ""
    assert HI.declare(repo, "buglane1") == ""  # idempotent, no refusal


def test_a_same_named_agent_in_another_session_is_not_overwritten(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "buglane57", scope="kilo:ses_a") == ""
    # Same name, different session: refreshing the tag would steal session A's record.
    refused = HI.declare(repo, "buglane57", scope="kilo:ses_b")
    assert refused
    assert "buglane57" in refused
    assert HI._read(key_file) == ("buglane57", {"kilo:ses_a"})


def test_an_untagged_record_is_not_reclaimed_by_a_scoped_declare(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "buglane57") == ""  # untagged: the shared namespace
    # A scoped caller with the same name cannot prove it owns the untagged record.
    refused = HI.declare(repo, "buglane57", scope="kilo:ses_b")
    assert refused
    assert HI._read(key_file) == ("buglane57", set())


def test_withdrawing_frees_the_key_for_the_same_session_only(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "lane-x", scope="kilo:ses_a") == ""
    # The same session's withdraw is provably its own removal and reports success.
    assert HI.declare(repo, "", scope="kilo:ses_a") == ""
    assert not key_file.exists()
    assert HI.declare(repo, "lane-y", scope="kilo:ses_a") == ""
    assert HI._read(key_file)[0] == "lane-y"


def test_a_withdraw_from_another_session_does_not_delete_its_record(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "lane-x", scope="kilo:ses_a") == ""
    # A different session withdrawing clears ONLY its own records, not this one.
    refused = HI.declare(repo, "", scope="kilo:ses_b")
    assert refused
    assert "lane-x" in refused
    assert HI._read(key_file) == ("lane-x", {"kilo:ses_a"})


def test_a_scoped_withdraw_does_not_delete_an_untagged_record(repo, monkeypatch):
    _shared_key(monkeypatch)
    key_file = HI._dir(repo) / "424242-99"

    assert HI.declare(repo, "buglane57") == ""  # untagged: the shared namespace
    # A scoped caller cannot prove it owns the untagged record, so it must not delete it.
    refused = HI.declare(repo, "", scope="kilo:ses_b")
    assert refused
    assert "buglane57" in refused
    assert HI._read(key_file) == ("buglane57", set())
