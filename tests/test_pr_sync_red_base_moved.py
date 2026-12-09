"""B-redproof-forge-base-window: a forge merge is held when the base tip is no longer the one
the standalone proof ran against (the forge CLIs bind the head, not the base)."""

from __future__ import annotations

from types import SimpleNamespace

from ddflow.config import Config
from ddflow.services import red_proof as RP
from ddflow.services.flow import _sync as S
from ddflow.services.flow import _sync_held as H  # the held-back checks live there
from ddflow.services.flow._report import SyncReport
from ddflow.services.gates import runner as GL

PROVED = "a" * 40
MOVED = "b" * 40


def _call(monkeypatch, tip_now: str, proof_target: str = PROVED):
    cfg = Config()
    cfg.merge.when_main_red = "promiscuous"
    proof = RP.Proof("c" * 40, proof_target, RP.PASSED)
    monkeypatch.setattr(H.W, "fetch", lambda *a, **k: None)
    monkeypatch.setattr(H, "_state", lambda log: None)
    monkeypatch.setattr(GL, "run_log_writer", lambda *a, **k: None)
    monkeypatch.setattr(RP, "forge_merge_hold", lambda *a, **k: ("", proof))
    monkeypatch.setattr(H, "_remote_tip", lambda *a: tip_now)
    monkeypatch.setattr(H, "_waiting", lambda item, info: {"item": item})
    info = SimpleNamespace(base="main", head_sha="c" * 40, url="u")
    it = SimpleNamespace(id="T1", branch="b")
    rep = SyncReport()
    forge = SimpleNamespace(base_queued=lambda base: False)
    held = H._held_for_red(None, cfg, None, forge, it, info, rep)
    return held, rep


def test_a_base_that_moved_since_the_proof_holds_the_forge_merge(monkeypatch) -> None:
    held, rep = _call(monkeypatch, MOVED)
    assert held
    assert "moved" in rep.waiting[0]["note"]


def test_an_unmoved_base_lets_the_forge_merge_go(monkeypatch) -> None:
    held, _ = _call(monkeypatch, PROVED)
    assert not held


def test_a_landing_on_another_base_than_the_proved_one_is_reported(monkeypatch) -> None:
    info = SimpleNamespace(base="main", url="u", merge_sha="m", commits=1)
    monkeypatch.setattr(S.W, "fetch", lambda *a, **k: None)
    monkeypatch.setattr(S, "_landing", lambda *a: {"landed_before": MOVED})
    rep = SyncReport()
    S._report_unproved_base(None, Config(), info, {"tip": PROVED}, rep, "T1")
    assert [c.what for c in rep.changes] == ["red_proof_base_moved"]
    rep = SyncReport()
    S._report_unproved_base(None, Config(), info, {}, rep, "T1")
    assert not rep.changes


def _off(monkeypatch, proved: dict, base_before: str):
    monkeypatch.setattr(H, "_waiting", lambda item, info: {"item": item})
    info = SimpleNamespace(base="main", head_sha="c" * 40)
    rep = SyncReport()
    return H._base_off_proof(SimpleNamespace(id="T1"), info, proved, base_before, rep), rep


def test_the_last_read_before_the_forge_call_holds_a_base_off_the_proof(monkeypatch) -> None:
    for seen in (MOVED, ""):  # moved, or unreadable
        held, rep = _off(monkeypatch, {"tip": PROVED}, seen)
        assert held and rep.waiting
    assert not _off(monkeypatch, {"tip": PROVED}, PROVED)[0]
    assert not _off(monkeypatch, {}, MOVED)[0]  # no proof was needed: nothing to compare
