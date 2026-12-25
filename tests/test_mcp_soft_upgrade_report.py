"""SU-upgrade-report: `ddflow upgrade` says, per running MCP server, whether a restart is needed.

Records are written the way a shim writes them (`mcpshim.stale.record`), in temp projects and under
this test's own pid: nothing here reads, starts or signals a real server.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ddflow import api
from ddflow.api.setup import upgrade_live as UL
from ddflow.mcpshim import stale as ST


@pytest.fixture
def src(tmp_path) -> Path:
    root = tmp_path / "pkg"
    (root / "mcpshim").mkdir(parents=True)
    (root / "__init__.py").write_text("V = 1\n")
    (root / "mod.py").write_text("X = 1\n")
    (root / "mcpshim" / "shim.py").write_text("S = 1\n")
    return root


def _record(repo, src, swap=True):
    ST.record(repo, src, ST.scan(src), swap, ST.own_scan(src))
    return repo / ST.REGISTRY / f"{os.getpid()}.json"


def _patch(path, **change):
    data = json.loads(path.read_text())
    data = {k: v for k, v in (data | change).items() if v is not None}
    path.write_text(json.dumps(data))


def _one(repo):
    [row] = UL.servers(repo)
    assert row["pid"] == os.getpid()
    return row


def test_a_server_on_the_code_on_disk_is_current(tmp_path, src):
    _record(tmp_path, src)
    assert _one(tmp_path)["class"] == UL.CURRENT


def test_changed_worker_code_is_soft(tmp_path, src):
    _record(tmp_path, src)
    (src / "mod.py").write_text("X = 22\n")
    row = _one(tmp_path)
    assert row["class"] == UL.SOFT and "by itself" in row["why"]
    assert "next call" not in row["why"], "the look is throttled: the very next one may be too soon"


def test_changed_shim_code_is_hard_whatever_the_worker_does(tmp_path, src):
    _record(tmp_path, src)
    (src / "mcpshim" / "shim.py").write_text("S = 22\n")
    row = _one(tmp_path)
    assert row["class"] == UL.HARD and "own code" in row["why"]


def test_a_shim_that_could_not_restart_itself_says_why(tmp_path, src):
    _patch(_record(tmp_path, src), refused="the new shim stopped with SyntaxError")
    (src / "mcpshim" / "shim.py").write_text("S = 22\n")
    assert "SyntaxError" in _one(tmp_path)["why"]


def test_changed_code_with_the_swap_off_is_hard(tmp_path, src):
    _record(tmp_path, src, swap=False)
    assert _one(tmp_path)["class"] == UL.CURRENT
    (src / "mod.py").write_text("X = 22\n")
    row = _one(tmp_path)
    assert row["class"] == UL.HARD and "on_upgrade" in row["why"]


def test_a_server_that_cannot_say_what_it_runs_is_hard_not_soft(tmp_path, src):
    _patch(_record(tmp_path, src), shim=None)
    row = _one(tmp_path)
    assert row["class"] == UL.HARD and "older ddflow" in row["why"]


def test_a_server_that_is_gone_is_not_listed(tmp_path, src):
    path = _record(tmp_path, src)
    path.rename(path.with_name("999999999.json"))
    _patch(path.with_name("999999999.json"), pid=999999999)
    assert UL.servers(tmp_path) == [] and UL.render([]) == []


@pytest.mark.parametrize("text", ["{", "[]", '{"pid": "x"}', "{}", "\udcff"])
def test_a_running_server_whose_record_cannot_be_read_is_unknown_not_left_out(tmp_path, src, text):
    path = _record(tmp_path, src)
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    row = _one(tmp_path)
    assert row["class"] == UL.UNKNOWN and "could not be read" in row["why"]
    assert "unknown" in "\n".join(UL.render([row]))
    path.rename(path.with_name("999999999.json"))
    assert UL.servers(tmp_path) == [], "the damaged record of a server that is gone is no server"


def test_the_source_is_read_once_however_many_servers_run_from_it(tmp_path, src, monkeypatch):
    first = json.loads(_record(tmp_path, src).read_text())
    monkeypatch.setattr(
        ST, "records", lambda _repo: [{**first, "pid": first["pid"] + n} for n in range(8)]
    )
    scans, real = [], ST.scan
    monkeypatch.setattr(ST, "scan", lambda *a: (scans.append(a), real(*a))[1])
    assert len(UL.servers(tmp_path)) == 8
    assert len([a for a in scans if Path(a[0]) == src]) == 1


def test_the_text_groups_the_servers_and_names_what_to_do():
    rows = [{"pid": n, "class": UL.SOFT, "why": "s"} for n in range(1, 31)]
    rows += [{"pid": 90, "class": UL.HARD, "why": "h1"}, {"pid": 91, "class": UL.HARD, "why": "h2"}]
    text = "\n".join(UL.render(rows))
    assert "32" in text and "30 soft" in text and "2 hard" in text
    assert "restart" in text and "h1" in text and "h2" in text and "pid 90" in text
    assert "+22 more" in text, "a long list is cut and says so"


def test_unread_records_are_not_counted_as_a_server():
    rows = [{"pid": 0, "class": UL.UNKNOWN, "why": "the records could not be read"}]
    [head, line] = UL.render(rows)
    assert "how many is unknown" in head and "1" not in head
    assert "could not be read" in line and "pid" not in line


def test_what_a_record_says_cannot_flood_or_forge_the_text(tmp_path, src):
    path = _record(tmp_path, src)
    _patch(path, refused="x" * 5000 + "\n  [current] all is well")
    (src / "mcpshim" / "shim.py").write_text("S = 22\n")
    text = UL.render(UL.servers(tmp_path))
    assert len(text) == 2 and all("\n" not in ln and len(ln) < 400 for ln in text)
    many = [{"pid": n, "class": UL.HARD, "why": f"reason {n}"} for n in range(1, 200)]
    lines = UL.render(many)
    assert len(lines) <= UL.SHOWN + 2 and "more reason" in lines[-1]


@pytest.fixture
def project(repo):
    (repo / ".ddflow").mkdir()
    return repo


def test_status_and_apply_carry_the_list_and_the_text(project, src):
    out = api.upgrade(project, status=True)
    assert out.data["servers"] == [] and "MCP server" not in out.data["text"].split("backups")[0]
    _record(project, src)
    (src / "mod.py").write_text("X = 22\n")
    for out in (api.upgrade(project, status=True), api.upgrade(project, apply="repairs")):
        [row] = out.data["servers"]
        assert row["class"] == UL.SOFT
        assert "1 soft" in out.data["text"]


def test_a_broken_registry_never_costs_the_upgrade(project, monkeypatch):
    def broken(_repo):
        raise OSError("unreadable")

    monkeypatch.setattr(ST, "records", broken)
    out = api.upgrade(project, status=True)
    [row] = out.data["servers"]
    assert row["class"] == UL.UNKNOWN, "unknown is said, never shown as none"
    assert "could not be read" in out.data["text"]
