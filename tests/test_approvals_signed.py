"""RA-channel-signed: an operator approves by an SSH signature over the canonical payload,
verified offline against the signer list (the agent may courier the signature it cannot
alter). ddflow never holds a key (D-CM-7); a missing ssh-keygen is ``unavailable``, never
``passed`` (r-unavailable-not-pass).

The signatures here are REAL `ssh-keygen -Y sign/verify` round-trips against a throwaway
ed25519 key and a fabricated allowed-signers file; no shipped key is created or read.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.approvals import request as R
from ddflow.services.approvals import signed as S
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

VERB = "gate.skip.failed_review"


@pytest.fixture
def log(repo):
    return EventLog(repo, "bot")


@pytest.fixture
def cfg(repo):
    return Config.load(repo)


def _state(log):
    return fold(log.read_all(), strict=False)


def _key(tmp_path: Path) -> Path:
    key = tmp_path / "id_ed25519"
    key.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
        check=True,
        capture_output=True,
    )
    return key


def _sign(payload: str, keyfile: Path, namespace: str = S.NAMESPACE) -> str:
    out = subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(keyfile)],
        input=payload,
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def _signers(keyfile: Path, principal: str) -> list[str]:
    return [f"{principal} {keyfile.with_suffix('.pub').read_text().strip()}"]


def _configure_signers(repo: Path, tmp_path: Path, keyfile: Path, principal: str) -> list[str]:
    entries = _signers(keyfile, principal)
    signers_file = tmp_path / "allowed_signers"
    signers_file.write_text("\n".join(entries) + "\n")
    subprocess.run(
        ["git", "-C", str(repo), "config", "gpg.ssh.allowedSignersFile", str(signers_file)],
        check=True,
    )
    return entries


def _file(log, cfg):
    canon = Canon(verb=VERB, agent="bot", item="T1", target="critic", state="s1")
    filed = R.file(log, cfg, _state(log), canon, reason="r")
    return asks_of(_state(log))[filed.id]


def test_payload_text_is_canonical_and_binds_every_field():
    p = S.payload_text("Qabc", "d1", "approved", "2026-11-16T00:00:00Z")
    assert p == (
        "namespace=ddflow-approval\n"
        "ask=Qabc\n"
        "digest=d1\n"
        "outcome=approved\n"
        "expires=2026-11-16T00:00:00Z\n"
    )
    # the outcome is part of what is signed: approving is not denying
    assert S.payload_text("Qabc", "d1", "approved", "t") != S.payload_text(
        "Qabc", "d1", "denied", "t"
    )
    # the digest is part of what is signed: a widened command is not approved
    assert S.payload_text("Qabc", "d1", "approved", "t") != S.payload_text(
        "Qabc", "d2", "approved", "t"
    )


def test_verify_signature_accepts_a_valid_signature(tmp_path):
    key = _key(tmp_path)
    principal = "operator@example"
    p = S.payload_text("Qabc", "d1", "approved", "2026-11-16T00:00:00Z")
    sig = _sign(p, key)
    res = S.verify_signature(p, sig, signers=_signers(key, principal))
    assert res.ok
    assert res.principal == principal


def test_verify_signature_refuses_a_tampered_payload(tmp_path):
    key = _key(tmp_path)
    p = S.payload_text("Qabc", "d1", "approved", "2026-11-16T00:00:00Z")
    sig = _sign(p, key)
    tampered = p.replace("digest=d1", "digest=d2")
    assert not S.verify_signature(tampered, sig, signers=_signers(key, "operator@example"))


def test_verify_signature_refuses_a_key_outside_the_signer_list(tmp_path):
    key = _key(tmp_path)
    other = _key(tmp_path / "other")
    p = S.payload_text("Qabc", "d1", "approved", "t")
    sig = _sign(p, key)
    res = S.verify_signature(p, sig, signers=_signers(other, "operator@example"))
    assert not res
    assert "no configured signer signed" in res.message


def test_verify_signature_refuses_a_wrong_namespace(tmp_path):
    key = _key(tmp_path)
    p = S.payload_text("Qabc", "d1", "approved", "t")
    sig = _sign(p, key, namespace="some-other-namespace")
    res = S.verify_signature(p, sig, signers=_signers(key, "operator@example"))
    assert not res


def test_verify_signature_refuses_a_non_signature_blob(tmp_path):
    key = _key(tmp_path)
    res = S.verify_signature(
        S.payload_text("Qabc", "d1", "approved", "t"),
        "not an ssh signature",
        signers=_signers(key, "operator@example"),
    )
    assert not res


def test_verify_signature_is_unavailable_without_ssh_keygen(tmp_path, monkeypatch):
    key = _key(tmp_path)
    monkeypatch.setattr(S, "tool", lambda: None)
    with pytest.raises(S.ChannelUnavailable):
        S.verify_signature(
            S.payload_text("Qabc", "d1", "approved", "t"),
            "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----\n",
            signers=_signers(key, "operator@example"),
        )


def test_verify_signature_is_unavailable_without_signers(tmp_path):
    key = _key(tmp_path)
    p = S.payload_text("Qabc", "d1", "approved", "t")
    with pytest.raises(S.ChannelUnavailable):
        S.verify_signature(p, _sign(p, key), signers=[])


def test_signers_entries_falls_back_to_the_commit_allowed_signers_file(repo, cfg, tmp_path):
    key = _key(tmp_path)
    entries = _configure_signers(repo, tmp_path, key, "operator@example")
    assert S.signers_entries(cfg, repo) == entries


def test_answer_records_level_4_via_the_signed_channel(repo, log, cfg, tmp_path):
    key = _key(tmp_path)
    _configure_signers(repo, tmp_path, key, "op@example")
    row = _file(log, cfg)
    sig = _sign(S.payload_text(row["id"], row["digest"], "approved", row["expires_at"]), key)
    S.answer(log, cfg, row["id"], "approved", signature=sig)
    got = asks_of(_state(log))[row["id"]]
    assert got["state"] == "answered"
    assert got["outcome"] == "approved"
    assert got["via"] == "signed"
    assert E.verified_level(got, cfg) == S.LEVEL


def test_answer_can_record_a_denial(repo, log, cfg, tmp_path):
    key = _key(tmp_path)
    _configure_signers(repo, tmp_path, key, "op@example")
    row = _file(log, cfg)
    sig = _sign(S.payload_text(row["id"], row["digest"], "denied", row["expires_at"]), key)
    S.answer(log, cfg, row["id"], "denied", signature=sig)
    assert asks_of(_state(log))[row["id"]]["outcome"] == "denied"


def test_answer_refuses_a_signature_over_the_other_outcome(repo, log, cfg, tmp_path):
    """The agent couriers a signature; it approves EXACTLY the outcome signed, so a
    denied-signature cannot be spent as an approve (and vice versa)."""
    key = _key(tmp_path)
    _configure_signers(repo, tmp_path, key, "op@example")
    row = _file(log, cfg)
    deny_sig = _sign(S.payload_text(row["id"], row["digest"], "denied", row["expires_at"]), key)
    with pytest.raises(E.AskRefused):
        S.answer(log, cfg, row["id"], "approved", signature=deny_sig)


def test_level_verifier__rechecks_the_signature_from_the_row_alone(repo, log, cfg, tmp_path):
    key = _key(tmp_path)
    _configure_signers(repo, tmp_path, key, "op@example")
    row = _file(log, cfg)
    sig = _sign(S.payload_text(row["id"], row["digest"], "approved", row["expires_at"]), key)
    S.answer(log, cfg, row["id"], "approved", signature=sig)
    got = asks_of(_state(log))[row["id"]]
    assert S.VIA in E.LEVEL_VERIFIERS
    assert S.verify(got, cfg) is True
    assert E.verified_level(got, cfg) == S.LEVEL


def test_level_verifier__rejects_a_hand_written_signed_answer(log, cfg):
    """An ask.answered line appended by hand claims level 4, but no signature verifies: the
    level verifier says no, so the claimed level is not believed (the Finding 1 gap)."""
    row = _file(log, cfg)
    fake = {
        "id": row["id"],
        "digest": row["digest"],
        "outcome": "approved",
        "expires_at": row["expires_at"],
        "via": "signed",
        "proof": "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----\n",
    }
    assert S.verify(fake, cfg) is False
