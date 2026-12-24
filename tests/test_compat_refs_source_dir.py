"""A source folder named `ddflow` is a path, not the program (Bcf176baead).

The git hook that `ddflow hooks install` writes reads `PYTHONPATH="<checkout>" exec "<python>" ...`.
With the checkout in a folder named `ddflow` the scan of stale names took the quoted path for the
program and `exec` for its command, and doctor was red in every project such a checkout set up.
"""

from __future__ import annotations

import pytest
from helpers import git as _git

from ddflow.services import compat_refs as C
from ddflow.services.enforce import HOOK_MARKER
from ddflow.services.enforce import hooks as H

VOCAB = C.Vocabulary(
    commands=frozenset({("next",), ("hooks",), ("hooks", "check-msg"), ("hooks", "install")}),
    tools=frozenset(),
)


def _names(line: str) -> list[tuple[str, str]]:
    return [(r.text, r.status) for r in C.refs_in(line, VOCAB, code=True)]


@pytest.mark.parametrize(
    "line",
    [
        'PYTHONPATH="/src/ddflow" exec "/src/ddflow/.venv/bin/python3" -P -m ddflow hooks check-msg "$@"',
        'PYTHONPATH="/src/my checkout/ddflow" exec ddflow hooks check-msg',
        'PYTHONPATH="/src/it\'s/ddflow" exec ddflow hooks check-msg',
        "PYTHONPATH='/src/ddflow' exec /usr/bin/python3 -P -m ddflow hooks check-msg",
        'git -C "/src/ddflow" commit -q; ddflow hooks check-msg',
        'tool --root="/src/ddflow" build && ddflow hooks check-msg',
    ],
    ids=[
        "assignment",
        "space-in-path",
        "apostrophe-in-path",
        "single-quotes",
        "folder-option",
        "option-value",
    ],
)
def test_a_quoted_folder_named_ddflow_is_not_the_program(line):
    assert _names(line) == [("hooks check-msg", "ok")]


@pytest.mark.parametrize(
    "line",
    [
        '"/opt/bin/ddflow" bogus',
        'then exec "/opt/bin/ddflow" bogus',
        'if "/opt/bin/ddflow" bogus; then',
        'X="1" "/opt/bin/ddflow" bogus',
        'RUN="ddflow bogus"',
        'python -m "ddflow" bogus',
    ],
)
def test_a_quoted_program_is_still_read(line):
    assert _names(line) == [("bogus", "unknown")]


def test_the_hook_a_checkout_named_ddflow_writes_names_only_real_commands(tmp_path, monkeypatch):
    """The whole way: the hook line such a checkout writes, in a project's own git hook, as doctor
    reads it."""
    monkeypatch.setattr(H, "launch_parent", lambda: "/src/ddflow")
    monkeypatch.setattr(H, "_running_from_source", lambda: True)
    line = H.command_line("hooks check-msg", exec_=True, extra='"$@"')
    assert 'PYTHONPATH="/src/ddflow" exec' in line, "not the line this test is about"
    _git(tmp_path, "init", "-q")
    hook = tmp_path / ".git" / "hooks" / "commit-msg"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n# {HOOK_MARKER}\n{line}\n")

    assert C.scan(tmp_path, VOCAB) == []
    hook.write_text(hook.read_text().replace("check-msg", "check-nothing"))
    assert {f.ref.text for f in C.scan(tmp_path, VOCAB)} == {"hooks check-nothing"}  # it was read
