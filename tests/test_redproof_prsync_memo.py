"""B-redproof-prsync-reruns: a request held on a red base is not re-proved at every `pr sync`
while the head and the base tip are the same; a new head or tip, or a run that could not be
made, is run again."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import mainwatch as MW
from ddflow.services import red_proof as RP
from ddflow.services import red_proof_memo as M

HEAD = "c" * 40
TIP = "a" * 40
RED = ("tests/test_red.py::test_red",)


class _Calls(list):
    outcome: dict


@pytest.fixture
def calls(monkeypatch, tmp_path: Path) -> _Calls:
    ran = _Calls()
    state = MW.MainState(state="red", head=TIP, branch="main", failing=RED)
    monkeypatch.setattr(RP.MW, "current", lambda *a, **k: state)
    monkeypatch.setattr(RP.MW, "red_digests", lambda *a, **k: {})
    monkeypatch.setattr(RP.MW, "fixes_main", lambda *a, **k: False)
    monkeypatch.setattr(RP.MW, "merge_verdict", lambda cfg, st, item, proof=None: ("", ""))
    outcome = {"result": RP.PASSED}

    def prove(repo, cfg, *, source_sha, target_sha, **kw):
        ran.append((source_sha, target_sha))
        return RP.Proof(source_sha, target_sha, outcome["result"], tests=("t.py::a",))

    monkeypatch.setattr(RP, "prove", prove)
    ran.outcome = outcome
    return ran


def _ask(tmp_path: Path, head: str = HEAD, tip: str = TIP):
    cfg = Config()
    cfg.merge.when_main_red = "promiscuous"
    return RP.forge_merge_hold(
        tmp_path,
        cfg,
        None,
        "T1",
        base="main",
        head_sha=head,
        tip=lambda: tip,
        queued=lambda: False,
    )


def test_the_same_head_and_base_tip_is_proved_once(calls, tmp_path: Path) -> None:
    held1, proof1 = _ask(tmp_path)
    held2, proof2 = _ask(tmp_path)
    assert not held1 and not held2
    assert len(calls) == 1
    assert proof2 == proof1


def test_a_new_head_or_a_new_tip_is_proved_again(calls, tmp_path: Path) -> None:
    _ask(tmp_path)
    _ask(tmp_path, head="d" * 40)
    _ask(tmp_path, tip="b" * 40)
    assert len(calls) == 3


def test_a_run_that_could_not_be_made_is_not_remembered(calls, tmp_path: Path) -> None:
    calls.outcome["result"] = RP.UNAVAILABLE
    _ask(tmp_path)
    _ask(tmp_path)
    assert len(calls) == 2


def test_a_changed_configuration_is_proved_again(calls, tmp_path: Path) -> None:
    _ask(tmp_path)
    cfg = Config()
    cfg.merge.when_main_red = "promiscuous"
    cfg.flow.remote = "elsewhere"
    RP.forge_merge_hold(
        tmp_path, cfg, None, "T1", base="main", head_sha=HEAD, tip=lambda: TIP, queued=lambda: False
    )
    assert len(calls) == 2


def test_a_failed_run_is_remembered_too(calls, tmp_path: Path) -> None:
    calls.outcome["result"] = RP.FAILED
    _ask(tmp_path)
    _ask(tmp_path)
    assert len(calls) == 1


def test_the_fingerprint_is_the_same_in_every_process(tmp_path: Path) -> None:
    code = (
        "from ddflow.config import Config\n"
        "from ddflow.services.red_proof_memo import run_context\n"
        "print(run_context(Config(), None, {'a': 'b'}))\n"
    )
    seen = {
        subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(seen) == 1 and seen.pop().strip() != ""


def test_a_fingerprint_that_cannot_be_made_stable_switches_the_memo_off(
    calls, monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(RP, "run_context", lambda *a: "")
    _ask(tmp_path)
    _ask(tmp_path)
    assert len(calls) == 2
    assert M.run_context(object(), None, {}) == ""


def test_the_fingerprint_canonicalises_nested_sets_and_paths() -> None:
    a = {"s": {frozenset({"a", "b"}), frozenset({"b", "c"})}, "p": {Path("x"), Path("y")}}
    b = {"p": {Path("y"), Path("x")}, "s": {frozenset({"c", "b"}), frozenset({"b", "a"})}}
    assert M.run_context(a, None, {}) == M.run_context(b, None, {}) != ""


def test_a_non_text_dict_key_switches_the_memo_off() -> None:
    assert M.run_context({1: "a"}, None, {}) == ""
    assert M.run_context({"1": "a"}, None, {}) != ""


def test_a_cyclic_structure_switches_the_memo_off() -> None:
    loop: list = []
    loop.append(loop)
    assert M.run_context(loop, None, {}) == ""


def test_a_record_of_another_revision_is_a_miss(monkeypatch) -> None:
    before = M.run_context({}, None, {})
    monkeypatch.setattr(M, "REVISION", M.REVISION + 1)
    assert M.run_context({}, None, {}) != before
