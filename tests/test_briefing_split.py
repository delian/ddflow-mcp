"""`ddflow/views/markdown/briefing.py` was split into a package (r-small-files): every name it
defined still resolves from the old import path, through `ddflow.views.markdown`, and is the
very object its submodule defines; every part is under the size limit."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

import ddflow.views.markdown as M
import ddflow.views.markdown.briefing as B

#: What the single module defined before the split -- the names no caller may lose.
DEFINED = """
    BRIEF_DECISION_CHARS BRIEF_OTHER_JOBS SECTION_TRIMMED _CAPPED_SHOWN _SECTION_FLOOR
    _SECTION_MORE _SECTION_NAMED _SECTION_SHARE _allowances _append_entry _assemble _brief_current
    _brief_decisions _brief_jobs _brief_lessons _brief_memories _brief_ready _brief_recovery
    _brief_skills _fit_sections _gate_facts _last_prompt_of _own_recovery _record_id _resume_line
    _trim_section brief cap_held
""".split()
PARTS = ("recovery", "sections", "fit")


@pytest.mark.parametrize("name", DEFINED)
def test_a_name_resolves_from_the_old_path_and_the_markdown_package(name):
    if name in M._SUBMODULE_OF:  # the markdown package re-exports only the patch-covered names
        assert getattr(B, name) is getattr(M, name)
    owners = [p for p in PARTS if hasattr(importlib.import_module(f"{B.__name__}.{p}"), name)]
    assert any(
        getattr(importlib.import_module(f"{B.__name__}.{p}"), name) is getattr(B, name)
        for p in owners
    )


def test_the_old_module_file_is_gone_and_every_part_is_under_the_limit():
    root = Path(B.__file__).parent
    assert Path(B.__file__).name == "__init__.py"
    assert not (root.parent / "briefing.py").exists(), "the old module file is still there"
    for part in PARTS:
        size = (root / f"{part}.py").stat().st_size
        assert size < 30000, f"{part}.py is {size} bytes"
