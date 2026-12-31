"""A patch text ddflow cannot read is refused whatever else the call names
(B-unreadable-patch-with-path-arg-allowed).

The patch tool writes what its patch text says, not `path`: with one path argument beside it, the
call was judged as a write of that path alone and the patch's files were never lease-checked.
"""

from __future__ import annotations

import pytest

from ddflow.services.swarm import lanehooks_check as CK

READABLE = "*** Begin Patch\n*** Add File: src/a.py\n+x\n*** End Patch\n"
BESIDE = {"path": "src/ok.py"}


def _paths(tool: str, args: dict) -> list[str]:
    return CK.paths_of({"tool_name": tool, "tool_input": args})


@pytest.mark.parametrize(
    "tool, args",
    [
        ("patch", {"patchText": "nonsense", **BESIDE}),
        ("apply_patch", {"patchText": "", "filePath": "src/ok.py"}),
        # `patchText` is all such a tool writes from, so an empty one is read by nothing else
        ("patch", {"patchText": None, **BESIDE}),
        ("apply_patch", {"command": "nonsense", **BESIDE}),
        ("patch", {"mode": "patch", "patch": "nonsense", **BESIDE}),
        ("apply_patch", {"command": ["apply_patch", READABLE], **BESIDE}),
        # a header in some other argument does not make the patch text readable
        ("patch", {"patchText": "nonsense", "note": READABLE}),
    ],
)
def test_a_patch_text_that_names_no_file_is_refused(tool, args):
    assert str(CK.UNREADABLE_PATCH) in [str(p) for p in _paths(tool, args)]


@pytest.mark.parametrize(
    "tool, args, names",
    [
        ("patch", {"patchText": READABLE, **BESIDE}, ["src/a.py", "src/ok.py"]),
        ("apply_patch", {"command": READABLE}, ["src/a.py"]),
        # Hermes's replace mode carries no patch text: the path is what it writes
        (
            "patch",
            {"mode": "replace", "old_string": "a", "new_string": "b", **BESIDE},
            ["src/ok.py"],
        ),
        ("patch", {"mode": "replace", "patch": "", "command": None, **BESIDE}, ["src/ok.py"]),
    ],
)
def test_a_call_that_can_be_read_names_its_files(tool, args, names):
    assert _paths(tool, args) == names


def test_copilot_s_patch_call_is_judged_the_same_way():
    args = '{"command": "nonsense", "path": "src/ok.py"}'
    found = CK.paths_of({"toolName": "apply_patch", "toolArgs": args}, ())
    assert str(CK.UNREADABLE_PATCH) in [str(p) for p in found]
