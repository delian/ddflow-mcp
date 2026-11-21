"""B57502a8f4d: an MCP server older than the code on disk says so instead of 'internal error'.

The stale state is simulated the way it happens: the server armed itself on a package, then a
file of that package changed (a lazy import then meets the new code)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from ddflow.surfaces import mcp_codeskew as CS
from ddflow.surfaces.mcp import Server

CANNOT = "cannot import name CI_SUITE_SCOPES from ddflow.config_sections.ci"


@pytest.fixture
def pkg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A tiny package the server 'started' on; `change()` edits it afterwards."""
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "ci.py").write_text("CI_SUITE_SCOPES = 1\n", encoding="utf-8")
    (root / "other.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.setattr(CS, "_START", {})
    monkeypatch.delenv("DDFLOW_MCP_ON_UPGRADE", raising=False)
    monkeypatch.delenv("DDFLOW_MCP_STALE_CHECK_EVERY_S", raising=False)
    CS.arm(root, loaded_ns=time.time_ns())  # 'loaded' after the files were written

    def change() -> None:
        (root / "ci.py").write_text("CI_SUITE_SCOPES = 1\nNEW = 2\n", encoding="utf-8")

    return change


def _call(srv: Server, name: str, args: dict | None = None) -> dict:
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"as_agent": "me", **(args or {})}},
        }
    )
    return reply["result"]


def _texts(res: dict) -> str:
    return "\n".join(c["text"] for c in res["content"])


def _failing(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def boom(self: Any, *a: Any, **k: Any) -> Any:
        raise exc

    monkeypatch.setattr(Server, "_invoke", boom)


def test_a_lazy_import_error_on_a_stale_server_says_restart_and_may_have_landed(
    repo: Path, pkg, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg()
    _failing(monkeypatch, ImportError(CANNOT))
    res = _call(Server(repo), "ddflow_merge", {"id": "fix-X"})
    text = res["content"][0]["text"]
    assert res["_meta"]["restart_required"] is True and res["_meta"]["exit"] == 3
    assert "older than the ddflow code on disk" in text and "ci.py" in text
    assert "restart the MCP server" in text and CANNOT in text
    assert "merge may already have landed" in text
    assert "git log main" in text and "ddflow show fix-X" in text


def test_another_tool_is_told_the_call_may_have_taken_effect(
    repo: Path, pkg, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg()
    _failing(monkeypatch, AttributeError("module has no attribute 'x'"))
    text = _call(Server(repo), "ddflow_phase_add", {"id": "P", "title": "t"})["content"][0]["text"]
    assert "may already have taken effect" in text and "landed" not in text


def test_an_import_error_on_a_current_server_is_not_misdiagnosed(
    repo: Path, pkg, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failing(monkeypatch, ImportError(CANNOT))
    with pytest.raises(ImportError):  # a real bug: the transport answers it as an internal error
        _call(Server(repo), "ddflow_merge", {"id": "fix-X"})


def test_an_unarmed_server_says_nothing(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CS, "_START", {})
    _failing(monkeypatch, ImportError(CANNOT))
    with pytest.raises(ImportError):
        _call(Server(repo), "ddflow_merge", {"id": "fix-X"})


def test_an_argument_error_on_a_stale_server_gets_the_note(
    repo: Path, pkg, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown knob from a stale config section is a ValueError the caller did not cause."""
    pkg()
    _failing(monkeypatch, ValueError("unknown knob 'ci.suite_scopes'"))
    res = _call(Server(repo), "ddflow_configure")
    assert res["isError"] is True
    assert "bad arguments: unknown knob" in res["content"][0]["text"]
    assert "older than the code on disk" in _texts(res)


def test_a_successful_call_carries_the_note_once(
    repo: Path, pkg, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DDFLOW_MCP_STALE_CHECK_EVERY_S", "0")
    srv = Server(repo)
    assert "older than the code" not in _texts(_call(srv, "ddflow_status"))
    pkg()
    first = _texts(_call(srv, "ddflow_status"))
    assert "older than the code on disk" in first and "ci.py" in first
    assert "older than the code" not in _texts(_call(srv, "ddflow_status")), "said twice"


def test_the_look_is_throttled(repo: Path, pkg, monkeypatch: pytest.MonkeyPatch) -> None:
    srv = Server(repo)
    _call(srv, "ddflow_status")  # the look happens here: nothing changed yet
    pkg()
    assert "older than the code" not in _texts(_call(srv, "ddflow_status")), "looked again"
    monkeypatch.setenv("DDFLOW_MCP_STALE_CHECK_EVERY_S", "0")
    assert "older than the code" in _texts(_call(srv, "ddflow_status"))


def test_off_says_nothing_on_success(repo: Path, pkg, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DDFLOW_MCP_ON_UPGRADE", "off")
    pkg()
    assert "older than the code" not in _texts(_call(Server(repo), "ddflow_status"))


def test_scan_is_bounded_and_ignores_caches(tmp_path: Path) -> None:
    for i in range(6):
        (tmp_path / f"m{i}.py").write_text("", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "c.py").write_text("", encoding="utf-8")
    assert len(CS.scan(tmp_path, limit=4)) == 4
    assert sorted(CS.scan(tmp_path)) == [f"m{i}.py" for i in range(6)]


def test_added_and_removed_files_count_as_changes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(CS, "_START", {})
    (tmp_path / "a.py").write_text("1\n", encoding="utf-8")
    CS.arm(tmp_path, loaded_ns=time.time_ns())
    assert CS.changed() == []
    (tmp_path / "b.py").write_text("1\n", encoding="utf-8")
    (tmp_path / "a.py").unlink()
    assert CS.changed() == ["a.py", "b.py"]


def test_a_background_start_snapshot_is_waited_for(tmp_path: Path, monkeypatch) -> None:
    """`serve` arms on a thread so the handshake is not delayed; a look still sees the start."""
    monkeypatch.setattr(CS, "_START", {})
    (tmp_path / "a.py").write_text("1\n", encoding="utf-8")
    CS.arm(tmp_path, background=True, loaded_ns=time.time_ns() + 10**12)  # a loaded-after-all
    CS.arm(tmp_path, background=True)  # idempotent
    assert CS.changed() == []


def test_a_change_before_the_snapshot_is_still_seen(tmp_path: Path, monkeypatch) -> None:
    """The snapshot can be taken after the file already changed (a thread that scanned late, or
    the window between the imports and `serve`): a file modified after the process began loading
    code is a change whatever the snapshot holds. Deterministic: the snapshot is synchronous and
    'loaded' is before the write."""
    monkeypatch.setattr(CS, "_START", {})
    loaded = time.time_ns() - 10**9
    (tmp_path / "late.py").write_text("1\n", encoding="utf-8")
    CS.arm(tmp_path, loaded_ns=loaded)  # the baseline already holds late.py
    assert CS.changed() == ["late.py"]
    monkeypatch.setattr(CS, "_START", {})
    CS.arm(tmp_path, loaded_ns=time.time_ns() + 10**12)  # loaded after the write: not a change
    assert CS.changed() == []


def test_one_unreadable_file_does_not_drop_its_siblings(tmp_path: Path, monkeypatch) -> None:
    """A file vanishing mid-walk (a checkout) skips only itself: the rest of the directory must
    not look added or removed, or an in-sync server would call itself stale."""
    import os

    class _Entry:
        def __init__(self, name: str) -> None:
            self.name, self.path = name, str(tmp_path / name)

        def is_dir(self, follow_symlinks: bool = True) -> bool:
            return False

        def stat(self):
            if self.name == "a.py":  # the first one raises; its siblings follow it
                raise FileNotFoundError("gone")
            return os.stat_result((0, 0, 0, 1, 0, 0, 7, 0, 5, 0))

    class _Entries:
        def __init__(self, path: str) -> None:
            pass

        def __enter__(self):
            return iter([_Entry("a.py"), _Entry("b.py"), _Entry("c.py")])

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(CS.os, "scandir", _Entries)
    assert sorted(CS.scan(tmp_path)) == ["b.py", "c.py"]
