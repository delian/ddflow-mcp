"""A lane reads the answer the control session's harness wrote, though its own HOME is private
(B5b0136c1df): transcript roots written `~/...` mean the OPERATOR's home, not the reader's."""

from __future__ import annotations

# ruff: noqa: F811 -- the fixtures are imported, then named as parameters
import json
import sys
import time

from test_approvals_harness import (  # noqa: F401 -- fixtures of the harness tests
    _a_person,
    _answered,
    _asked,
    _question,
    _state,
    cfg,
    log,
)

from ddflow.core.handlers.asks import asks_of
from ddflow.services import lane_driver as ld
from ddflow.services import lane_headless as lh
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import question as Q


def _attested_from_operator_home(monkeypatch, tmp_path, log, cfg):
    real = tmp_path / "real-home"
    projects = real / ".claude" / "projects" / "slug"
    projects.mkdir(parents=True)
    cfg.approvals.transcript_dirs = ["~/.claude/projects"]
    monkeypatch.setenv("HOME", str(real))
    monkeypatch.delenv(H.OPERATOR_HOME_ENV, raising=False)
    row = _question(log, cfg, options=("alpha", "beta"))
    rows = [
        _asked(row["text"] + f" [{row['id']}]"),
        _answered(row["text"] + f" [{row['id']}]", "alpha"),
    ]
    (projects / "ctl.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    ok, message = H.attest(log, cfg, row["id"])
    assert ok, message
    return real, asks_of(_state(log))[row["id"]]


def test_a_lane_with_a_private_home_still_verifies_the_harness_answer(
    monkeypatch, tmp_path, log, cfg
):
    real, answered = _attested_from_operator_home(monkeypatch, tmp_path, log, cfg)
    lane_home = tmp_path / "ddflow-lane-x"
    lane_home.mkdir()
    monkeypatch.setenv("HOME", str(lane_home))
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(real))
    assert Q.unproven(answered, cfg) == ""


def test_without_the_operator_home_the_reader_home_is_used(monkeypatch, tmp_path, log, cfg):
    _real, answered = _attested_from_operator_home(monkeypatch, tmp_path, log, cfg)
    assert Q.unproven(answered, cfg) == ""  # same HOME: unchanged behaviour
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    assert "no longer proves" in Q.unproven(answered, cfg)  # no hint: nothing found, as before


def test_a_launched_lane_is_told_the_operator_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(H.OPERATOR_HOME_ENV, raising=False)
    out = tmp_path / "out.txt"
    code = f"import os;open({str(out)!r},'w').write(os.environ.get('DDFLOW_OPERATOR_HOME','')+'|'+os.environ['HOME'])"
    h = lh.ProcessHeadless().start(
        ld.LaunchSpec(name="t", argv=(sys.executable, "-c", code), cwd=tmp_path, pass_env=("PATH",))
    )
    assert not isinstance(h, ld.Result), h
    for _ in range(100):
        if out.exists() and out.read_text():
            break
        time.sleep(0.1)
    operator, lane_home = out.read_text().split("|")
    assert operator == str(tmp_path) and lane_home != operator


def test_the_readers_own_home_is_still_read_beside_the_operators(monkeypatch, tmp_path, cfg):
    lane_home, real = tmp_path / "lane", tmp_path / "real"
    cfg.approvals.transcript_dirs = ["~/store"]
    monkeypatch.setenv("HOME", str(lane_home))
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(real))
    assert [str(d) for d in H._dirs(cfg) if d.name == "store"] == [
        str(real / "store"),
        str(lane_home / "store"),
    ]


def test_a_reader_with_no_home_still_reads_the_operators(monkeypatch, tmp_path, cfg):
    """A minimal container: no HOME and no account entry must not make the scan fail."""
    from ddflow.adapters import platform as PLATFORM

    class NoHome:
        def home_dir(self):
            raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(tmp_path / "op"))
    monkeypatch.setattr(PLATFORM, "DEFAULT", NoHome())
    cfg.approvals.transcript_dirs = ["~/store"]
    assert [d.name for d in H._dirs(cfg) if d.name == "store"] == ["store"]
    assert H._dirs(cfg)[0] == tmp_path / "op" / "store"


def test_a_home_relative_root_with_no_home_is_skipped_not_the_working_directory(
    monkeypatch, tmp_path
):
    from ddflow.adapters import platform as PLATFORM
    from ddflow.services.approvals import _harness_scan as HS

    class NoHome:
        def home_dir(self):
            raise RuntimeError("Could not determine home directory.")

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.delenv(H.OPERATOR_HOME_ENV, raising=False)
    monkeypatch.setattr(PLATFORM, "DEFAULT", NoHome())
    assert HS.expand_roots("~/store") == []


def test_an_unresolvable_operator_place_does_not_hide_the_readers(monkeypatch, tmp_path):
    from ddflow.services.approvals import _harness_scan as HS

    op, lane = tmp_path / "op", tmp_path / "lane"
    op.mkdir()
    (lane / "store").mkdir(parents=True)
    (op / "store").symlink_to(op / "store")  # a loop: resolve() fails
    monkeypatch.setenv("HOME", str(lane))
    monkeypatch.setenv(H.OPERATOR_HOME_ENV, str(op))
    assert HS._root_depth(str(lane / "store" / "t.jsonl"), ["~/store"]) > 0
