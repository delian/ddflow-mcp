"""The read-only tool names are descriptor data, not a module list (B-read-tools-module-list)."""

from __future__ import annotations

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


def test_a_descriptor_read_tool_is_found_case_insensitively(monkeypatch):
    assert "peek_file" not in CK.known_read_tools()
    assert "peek_file" in CK.known_read_tools(["Peek_File"])


def test_an_unknown_tool_with_a_path_is_still_judged_like_a_write():
    assert CK.paths_of({"tool_name": "zap", "tool_input": {"path": "src/x.py"}}) == ["src/x.py"]
