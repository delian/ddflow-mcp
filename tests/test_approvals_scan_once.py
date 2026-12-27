"""One command reads each transcript store once, however many recorded answers it re-verifies.

Bug B64e4ac13f4: `ddflow doctor` re-verifies every spent harness answer, and each check read the
stores again. A store too big to query inside the deadline failed every time, so each answer
paid the whole deadline again, and doctor did not finish in 25 minutes."""

from __future__ import annotations

from pathlib import Path

import pytest

import ddflow.services.gates  # noqa: F401 -- approvals imports cleanly only after the gates
from ddflow.api import approvals as API
from ddflow.api.reporting import health as HL
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.services.approvals import _harness_scan as S
from ddflow.services.approvals import audit as AU
from ddflow.services.approvals import overrides as OVR

ASKS = 5


@pytest.fixture
def reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A home of its own, and the list of queries made against the transcript stores."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv(S.OPERATOR_HOME_ENV, str(tmp_path / "home"))
    seen: list[str] = []
    real = S.read_only_rows

    def counted(path, *args, **kwargs):
        seen.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(S, "read_only_rows", counted)
    return seen


def _broken_store(tmp_path: Path) -> Path:
    db = tmp_path / "kilo.db"
    db.write_bytes(b"SQLite format 3\x00" + b"\xff" * 512)  # the magic header, nothing behind it
    return db


def _spent_asks(uses: int) -> dict:
    return {
        f"Q{n}": {
            "id": f"Q{n}", "subject": f"T{n}", "type": "approval", "via": "harness", "level": 2,
            "state": "answered", "outcome": "approved", "answered_by": "operator",
            "requested_at": "2026-01-01T00:00:00Z", "proof": f"kilo:{n}", "options": [],
            "verb": "claim.force", "text": "approve?", "digest": "d" * 64,
            "opened_window": False,
            "consumed": [{"by": "a", "at": "2026-01-01T00:00:00Z", "verb": "claim.force",
                          "grade": ""}] * uses,
        }
        for n in range(ASKS)
    }  # fmt: skip


def test_overrides_reads_an_unreadable_store_once(
    tmp_path: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    asks = _spent_asks(uses=3)
    monkeypatch.setattr(OVR, "asks_of", lambda state: asks)
    cfg = Config()
    cfg.approvals.transcript_dirs = [str(_broken_store(tmp_path))]

    rows = OVR.rows([], None, cfg)

    assert len(rows) == ASKS * 3
    assert {r["level"] for r in rows} == {1}  # unread is unproven, never a pass
    assert len(reads) == 1
    OVR.rows([], None, cfg)  # the next command tries the store again
    assert len(reads) == 2


def test_each_ask_is_verified_once_however_often_it_was_spent(
    reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    checked: list[str] = []
    monkeypatch.setattr(OVR, "asks_of", lambda state: _spent_asks(uses=4))
    monkeypatch.setattr(OVR.E, "verified_level", lambda ask, cfg: checked.append(ask["id"]) or 2)

    assert len(OVR.rows([], None, Config())) == ASKS * 4
    assert len(checked) == ASKS


def test_doctor_reads_the_stores_once_for_both_of_its_checks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[object] = []
    monkeypatch.setattr(HL.OVR, "notes", lambda *a: held.append(S._READ.get()) or [])
    monkeypatch.setattr(HL.AUD, "findings", lambda *a: held.append(S._READ.get()) or [])

    HL.doctor(repo)

    assert len(held) == 2 and held[0] is not None and held[0] is held[1]


def test_a_store_written_during_the_command_is_read_once(
    tmp_path: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live session writes its store while the command runs."""
    db = tmp_path / "kilo.db"
    db.write_bytes(b"x")
    monkeypatch.setattr(S, "read_only_rows", lambda path, *a, **k: reads.append(str(path)) or [])
    with S.one_read():
        for n in range(ASKS):
            assert S.scan_kilo(db, "q", "Q1", 0.0) == []
            db.write_bytes(b"x" * (n + 2))
    assert len(reads) == 1
    S.scan_kilo(db, "q", "Q1", 0.0)  # outside it the change is seen
    assert len(reads) == 2


@pytest.mark.parametrize("command", ["rows", "findings"])
def test_the_approvals_log_reads_an_unreadable_store_once(
    tmp_path: Path, reads: list[str], monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    asks = {
        k: {**v, "requested_by": "a", "tier": "T2", "min_level": 1, "answered_at": "", "used": 3,
            "uses": 3, "notify": 0, "policy": "", "human": True, "source": "harness",
            "code_hash": "", "answered_digest": "d" * 64, "use_ttl_s": 0}
        for k, v in _spent_asks(uses=3).items()
    }  # fmt: skip
    monkeypatch.setattr(AU, "asks_of", lambda state: asks)
    cfg = Config()
    cfg.approvals.transcript_dirs = [str(_broken_store(tmp_path))]

    assert isinstance(getattr(AU, command)(fold([]), cfg), list)

    assert len(reads) == 1


def test_one_approvals_log_command_shares_one_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[object] = []
    monkeypatch.setattr(API.AU, "rows", lambda *a, **k: held.append(S._READ.get()) or [])
    monkeypatch.setattr(API.AU, "findings", lambda *a, **k: held.append(S._READ.get()) or [])

    API.approvals_log(repo)

    assert len(held) == 2 and held[0] is not None and held[0] is held[1]
