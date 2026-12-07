"""The read-only tool names are descriptor data, not a module list (B-read-tools-module-list)."""

from __future__ import annotations

import dataclasses

import pytest

from ddflow.services import harnessreg as HR
from ddflow.services.swarm import lanehooks_check as CK

#: The names the module list held before it moved into the descriptors: behaviour must not change.
FORMER = (
    "read",
    "read_file",
    "read_many_files",
    "view",
    "view_file",
    "grep",
    "grep_search",
    "search_files",
    "search_file_content",
    "glob",
    "ls",
    "list_directory",
)


def test_no_module_level_read_tool_list_remains():
    assert not hasattr(CK, "READ_TOOLS")


@pytest.mark.parametrize("tool", FORMER)
def test_every_former_read_tool_is_still_never_judged_as_a_write(tool):
    for spelling in (tool, tool.upper(), tool.title()):
        assert CK.paths_of({"tool_name": spelling, "tool_input": {"path": "src/x.py"}}) == []


def test_the_descriptors_declare_the_names():
    declared = {t.lower() for h in HR.load() if h.hooks for t in h.hooks.read_tools}
    assert set(FORMER) <= declared


def test_the_guard_reads_a_name_a_descriptor_declares(monkeypatch):
    """A new agent's read tool is descriptor data: declared there, the guard stops judging it."""
    call = {"tool_name": "Peek_File", "tool_input": {"path": "src/x.py"}}
    assert CK.paths_of(call) == ["src/x.py"]
    real = HR.load()[0]
    declaring = dataclasses.replace(
        real, hooks=dataclasses.replace(real.hooks, read_tools=("peek_FILE",))
    )
    monkeypatch.setattr(HR, "load", lambda directory=None: (declaring,))
    assert CK.known_read_tools() == {"peek_file"}
    assert CK.paths_of(call) == []
    assert CK.known_read_tools(["Other"]) == {"peek_file", "other"}


def test_an_unknown_tool_with_a_path_is_still_judged_like_a_write():
    assert CK.paths_of({"tool_name": "zap", "tool_input": {"path": "src/x.py"}}) == ["src/x.py"]
