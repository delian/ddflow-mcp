"""Whether every rules file an agent reads is there and current."""

from __future__ import annotations

import re
from pathlib import Path

from ._aider import _aider_lists_agents_md
from ._claude_md import claude_md_state
from ._rules import (
    CURRENT,
    MISSING,
    NOT_BINDING,
    RULES_FILES,
    STALE,
    RulesState,
    _block_state,
    _stamped,
    adopted_agents,
    block_count,
    block_edited,
    block_newer,
    has_been_adopted,
    native_rule_text,
    project_body,
)
from ._targets import FORM_AIDER, FORM_BLOCK, NATIVE_RULES


def rules_status(repo: Path, *, docs_dir: str = "docs/ddflow") -> list[RulesState]:
    """Is every agent-facing rules file present and CURRENT?

    Nothing checked this before. `adopt` writes the block idempotently and then nobody
    looks again — so a deleted `AGENTS.md`, a block someone stripped, or a block written by
    an older ddflow all left the agent reading rules that were absent, incomplete or wrong,
    with every surface reporting the project as adopted because `.ddflow/config.toml`
    existed. Adoption is judged by a config file; the INSTRUCTIONS are a separate fact.

    `CLAUDE.md` is reported only if it already exists: creating it in a project that does
    not use Claude Code would be noise, and its absence is not a defect.
    """
    # An UNADOPTED project has no rules file and should not be told it is missing one: that
    # is what `setup_todo` and the handshake's adoption offer are for. Reporting it here
    # would put "AGENTS.md does not exist" in front of an operator who has not asked for
    # AGENTS.md — which is noise, and noise on every call.
    if not has_been_adopted(repo, docs_dir=docs_dir):
        return []
    out: list[RulesState] = []
    want = project_body(docs_dir).strip()
    for name in RULES_FILES:
        path = Path(repo) / name
        if not path.exists():
            if name != "AGENTS.md":
                continue  # not a defect — see the docstring
            out.append(RulesState(name, MISSING))
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        state = _block_state(text, want)
        out.append(
            RulesState(
                name,
                claude_md_state(path, state) if name == "CLAUDE.md" else state,
                block_edited(text),
                _stamped(text),
                block_newer(text),
                block_count(text),
            )
        )

    # The NATIVE surfaces, which for some agents OUTRANK `AGENTS.md` and are therefore what
    # actually binds. Cursor's precedence is Team Rules > Project Rules > User Rules >
    # `.cursorrules` > `AGENTS.md`, so a project adopted for Cursor with a missing or drifted
    # `.cursor/rules/ddflow.mdc` has an agent that does not follow the rules — while
    # `AGENTS.md` sits there current and every check reported the project as fine. This was
    # the whole point of writing the native file and it was the one file nobody verified.
    #
    # No BEGIN/END markers here: the frontmatter has to be first for the rule to bind, so
    # the file is ddflow's entirely and `no_block` cannot apply. Missing, drifted, current.
    want_native = native_rule_text(docs_dir)
    want_block = want
    for key in adopted_agents(repo, docs_dir=docs_dir):
        rule = NATIVE_RULES.get(key)
        if rule is None:
            continue  # reads AGENTS.md directly, which the loop above already checked
        path = Path(repo) / rule.path
        if not path.is_file():
            out.append(RulesState(rule.path, MISSING))
            continue
        got = path.read_text(encoding="utf-8", errors="replace")
        if rule.form == FORM_AIDER:
            # Not a rules file: the question is whether Aider is TOLD to load AGENTS.md.
            listed = _aider_lists_agents_md(got)
            out.append(RulesState(rule.path, CURRENT if listed else NOT_BINDING))
            continue
        if rule.form == FORM_BLOCK:
            out.append(
                RulesState(
                    rule.path,
                    _block_state(got, want_block),
                    block_edited(got),
                    _stamped(got),
                    block_newer(got),
                    block_count(got),
                )
            )
            continue
        if got == want_native:
            out.append(RulesState(rule.path, CURRENT))
        elif not re.search(r"^alwaysApply:\s*true\s*$", got, re.M):
            # Checked BEFORE `stale`, because it is the more serious fault and a file that
            # does not bind is usually also textually different. Drifted text still gets
            # read; a rule with `alwaysApply: false` may never be loaded at all.
            out.append(RulesState(rule.path, NOT_BINDING))
        else:
            out.append(RulesState(rule.path, STALE))
    return out
