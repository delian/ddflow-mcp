"""Claude Code reads AGENTS.md by itself only while no CLAUDE.md exists, and follows an `@AGENTS.md`
import in one. So adopt's CLAUDE.md imports AGENTS.md (Badopt-claudemd-no-agents-import), and a
CLAUDE.md that imports it does not hold the managed block a second time (Badopt-block-twice-via-import).
https://code.claude.com/docs/en/memory#agents-md
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.services.adopt import (
    BLOCK,
    LEGACY_BEGIN,
    LEGACY_END,
    MISSING,
    NOT_BINDING,
    STALE,
    block_spans,
    project_section,
    rules_status,
)

OWN = "# Shop\n\nRun the tests with `make check`.\n"
IMPORT = "@AGENTS.md"


def _adopt(repo: Path, *more: str) -> str:
    code, out, err = run_cli(repo, "adopt", *(more or ("--agents", "claude")))
    assert code == 0, out + err
    return out


def _lines(path: Path) -> list[str]:
    return path.read_text("utf-8").splitlines()


def test_a_projects_own_agents_md_still_reaches_claude_code(repo: Path):
    (repo / "AGENTS.md").write_text(OWN)
    _adopt(repo)
    assert IMPORT in _lines(repo / "CLAUDE.md")
    assert not BLOCK.owns((repo / "CLAUDE.md").read_text())
    agents = (repo / "AGENTS.md").read_text()
    assert agents.startswith(OWN) and BLOCK.owns(agents)


@pytest.mark.parametrize(
    "line",
    [
        "@AGENTS.md",
        "@./AGENTS.md",
        "Read @AGENTS.md first.",
        "<code-block>x</code-block>\n\n@AGENTS.md",
        "<code\n\n@AGENTS.md",
    ],
)
def test_a_claude_md_that_imports_it_is_left_as_it_is(repo: Path, line: str):
    text = f"# Mine\n\n{line}\n\nUse plan mode.\n"
    (repo / "CLAUDE.md").write_text(text)
    _adopt(repo)
    _adopt(repo, "--refresh-docs")
    assert (repo / "CLAUDE.md").read_text() == text
    assert BLOCK.owns((repo / "AGENTS.md").read_text())


@pytest.mark.parametrize(
    "text",
    [
        "# Mine\n\nWrite `@AGENTS.md` to import it.\n",
        "# Mine\n\n```\n@AGENTS.md\n```\n",
        "# Mine\n\n<!--\n@AGENTS.md\n-->\n",
        "# Mine\n\nsee docs/@AGENTS.md and me@AGENTS.md\n",
        "# Mine\n\n@AGENTS.md.bak\n",
        "# Mine\n\nRead AGENTS.md.\n",
    ],
    ids=["code-span", "fence", "comment", "inside-a-word", "other-file", "only-words"],
)
def test_what_claude_code_does_not_import_still_gets_the_block(repo: Path, text: str):
    (repo / "CLAUDE.md").write_text(text)
    _adopt(repo)
    after = (repo / "CLAUDE.md").read_text()
    assert after.startswith(text.rstrip()) and BLOCK.owns(after)


def test_a_block_beside_the_import_goes_and_the_rest_stays(repo: Path):
    _adopt(repo)
    (repo / "CLAUDE.md").write_text(f"# Mine\n\n{IMPORT}\n\n{project_section()}\nUse plan mode.\n")
    _adopt(repo, "--refresh-docs")
    after = (repo / "CLAUDE.md").read_text()
    assert not BLOCK.owns(after)
    assert [x for x in after.splitlines() if x] == ["# Mine", IMPORT, "Use plan mode."]
    _adopt(repo, "--refresh-docs")
    assert (repo / "CLAUDE.md").read_text() == after


def test_a_hand_edited_block_is_kept_aside_before_it_goes(repo: Path):
    _adopt(repo)
    block = project_section().replace("\n", "\nMY RULE\n", 1)
    (repo / "CLAUDE.md").write_text(f"{IMPORT}\n\n{block}")
    _adopt(repo, "--refresh-docs")
    assert "MY RULE" not in (repo / "CLAUDE.md").read_text()
    assert "MY RULE" in (repo / "CLAUDE.md.local-edits").read_text()


def test_the_file_an_older_adopt_made_becomes_the_import(repo: Path):
    (repo / "AGENTS.md").write_text(OWN)
    _adopt(repo)
    (repo / "CLAUDE.md").write_text(f"# {repo.name}\n\n{project_section().strip()}\n")
    _adopt(repo, "--refresh-docs")
    assert IMPORT in _lines(repo / "CLAUDE.md")
    assert not BLOCK.owns((repo / "CLAUDE.md").read_text())


def test_a_persons_own_claude_md_without_the_import_gets_no_import(repo: Path):
    """They keep AGENTS.md out of Claude Code: that is theirs to decide."""
    (repo / "AGENTS.md").write_text(OWN)
    (repo / "CLAUDE.md").write_text("# Mine\n\nUse plan mode.\n")
    _adopt(repo)
    after = (repo / "CLAUDE.md").read_text()
    assert IMPORT not in _lines(repo / "CLAUDE.md") and BLOCK.owns(after)


@pytest.mark.parametrize("target", ["AGENTS.md", "CLAUDE.md"])
def test_one_file_under_both_names_keeps_its_block(repo: Path, target: str):
    other = "CLAUDE.md" if target == "AGENTS.md" else "AGENTS.md"
    (repo / target).write_text("")
    (repo / other).symlink_to(target)
    _adopt(repo)
    _adopt(repo, "--refresh-docs")
    text = (repo / target).read_text()
    assert (repo / other).is_symlink()
    assert BLOCK.owns(text) and IMPORT not in text.splitlines()


def test_the_block_stays_while_agents_md_could_not_take_it(repo: Path):
    (repo / "AGENTS.md").write_bytes(b"\xff\xfe not text")
    (repo / "CLAUDE.md").write_text(f"{IMPORT}\n\n{project_section()}")
    code, out, err = run_cli(repo, "adopt", "--agents", "claude")
    assert code == 1 and "SKIPPED AGENTS.md" in out + err, out + err
    assert BLOCK.owns((repo / "CLAUDE.md").read_text())


def test_the_plan_says_what_the_refresh_does_and_doctor_is_content(repo: Path):
    _adopt(repo)
    assert "CLAUDE.md" not in _doctor(repo)
    (repo / "CLAUDE.md").write_text(f"{IMPORT}\n\n{project_section()}")
    assert "CLAUDE.md" in _doctor(repo)
    before = (repo / "CLAUDE.md").read_bytes()
    plan = _adopt(repo, "--refresh-docs", "--plan")
    assert "would remove the managed block from CLAUDE.md" in plan
    assert (repo / "CLAUDE.md").read_bytes() == before
    _adopt(repo, "--refresh-docs")
    assert "CLAUDE.md is current" in _adopt(repo, "--refresh-docs", "--plan")
    assert "CLAUDE.md" not in _doctor(repo)


def _doctor(repo: Path) -> str:
    _code, out, err = run_cli(repo, "doctor")
    return "\n".join(x for x in (out + err).splitlines() if "CLAUDE.md" in x)


def _made_by_an_older_adopt(repo: Path) -> str:
    _adopt(repo)
    return f"# {repo.name}\n\n{project_section().strip()}\n"


@pytest.mark.parametrize("how", ["--refresh-docs", "--agents=claude"])
def test_the_replaced_file_is_backed_up_byte_for_byte(repo: Path, how: str):
    old = _made_by_an_older_adopt(repo).encode()
    (repo / "CLAUDE.md").write_bytes(old)
    out = _adopt(repo, how)
    assert (repo / "CLAUDE.md").read_bytes() != old
    saved = [p.read_bytes() for p in (repo / ".ddflow" / "backups").rglob("*CLAUDE.md*")]
    assert old in saved, out


@pytest.mark.parametrize(
    "change",
    [
        lambda t: t + "\nUse plan mode.\n",
        lambda t: "Use plan mode.\n\n" + t,
        lambda t: t.replace("# ", "# My ", 1),
        lambda t: t + "\n<!-- a note of mine -->\n",
        lambda t: t + "\n" + project_section() + "\nUse plan mode.\n",
    ],
    ids=["below", "above", "title", "comment", "below-two-blocks"],
)
def test_a_file_with_any_text_of_a_persons_own_is_never_replaced(repo: Path, change):
    mine = change(_made_by_an_older_adopt(repo))
    (repo / "CLAUDE.md").write_text(mine)
    for _ in range(3):  # nor by a later refresh, which finds the block the first one wrote
        _adopt(repo, "--refresh-docs")
        after = (repo / "CLAUDE.md").read_text()
        assert len(block_spans(after)) == 1 and IMPORT not in after.splitlines()
        assert _outside(after).split() == _outside(mine).split()


@pytest.mark.parametrize(
    ("change", "edited"),
    [
        (lambda t: t, False),
        (lambda t: t.replace("<!-- ddflow:end", "One rule more.\n<!-- ddflow:end", 1), True),
        (lambda t: re.sub(r" sha=\w+", " sha=000000000000", t, count=1), True),
        (lambda t: re.sub(r" ddflow=\S+ fmt=\d+ sha=\w+", "", t, count=1), False),
        (lambda t: f"{t[: t.index('<!--')]}{LEGACY_BEGIN}\nold words\n{LEGACY_END}\n", False),
        (lambda t: t + "\n" + project_section(), False),
        (lambda t: t + "\n" + project_section().replace("\n", "\nMY RULE\n", 1), True),
        (lambda t: t[: t.index("<!--")], False),
        (lambda t: "", False),
    ],
    ids=[
        "untouched",
        "edited",
        "digest",
        "no-digest",
        "legacy",
        "two",
        "two-one-edited",
        "only-the-title",
        "empty",
    ],
)
def test_a_file_with_only_ddflows_block_is_replaced_in_one_refresh(repo: Path, change, edited):
    """The operator's rule (Qbf8ca7d142): nothing beside the block but adopt's title, and the old file
    saved first. An edit inside the block is kept beside the file as well."""
    old = change(_made_by_an_older_adopt(repo))
    (repo / "CLAUDE.md").write_text(old)
    _adopt(repo, "--refresh-docs")
    after = (repo / "CLAUDE.md").read_text()
    assert IMPORT in after.splitlines() and not block_spans(after)
    saved = [p.read_text() for p in (repo / ".ddflow" / "backups").rglob("*CLAUDE.md*")]
    assert old in saved
    aside = repo / "CLAUDE.md.local-edits"
    assert aside.exists() == edited and (not edited or aside.read_text() == old)
    assert "CLAUDE.md is current" in _adopt(repo, "--refresh-docs", "--plan")
    assert "CLAUDE.md" not in _doctor(repo)


def _outside(text: str) -> str:
    for lo, hi in reversed(block_spans(text)):
        text = text[:lo] + text[hi:]
    return text


def test_the_plan_calls_a_block_adopt_just_wrote_current(repo: Path):
    """It compared the block with text it had not stripped, so every plan said `would update`."""
    _adopt(repo)
    assert "AGENTS.md is current" in _adopt(repo, "--refresh-docs", "--plan")


def test_a_block_a_newer_ddflow_wrote_stays_even_beside_a_second_one(repo: Path):
    _adopt(repo)
    newer = re.sub(r" fmt=\d+", " fmt=99", project_section(), count=1)
    text = f"{IMPORT}\n\n{newer}\n{project_section()}"
    (repo / "CLAUDE.md").write_text(text)
    code, out, err = run_cli(repo, "adopt", "--refresh-docs")
    assert code == 3 and "REFUSED CLAUDE.md" in out + err, out + err
    assert (repo / "CLAUDE.md").read_text() == text


def test_two_lone_backticks_in_two_paragraphs_do_not_hide_an_import(repo: Path):
    """A code span ends with its paragraph: Claude Code follows this import, so no block is added."""
    text = f"Use the ` key.\n\n{IMPORT}\n\nThe ` key again.\n"
    (repo / "CLAUDE.md").write_text(text)
    _adopt(repo)
    assert (repo / "CLAUDE.md").read_text() == text


@pytest.mark.parametrize(
    "text",
    [
        "# Mine\n\nWrite:\n\n    @AGENTS.md\n",
        "# Mine\n\nWrite:\n\n\t@AGENTS.md\n",
        "# Mine\n    @AGENTS.md\n",
        "    @AGENTS.md\n",
        "# Mine\n\n- Write:\n\n        @AGENTS.md\n",
        "# Mine\n\n>     @AGENTS.md\n",
        "# Mine\n\n>\t@AGENTS.md\n",
        "# Mine\n\n-     @AGENTS.md\n",
        "# Mine\n\n- Read first:\n    @AGENTS.md\n",
    ],
    ids=[
        "code",
        "tab",
        "after-a-title",
        "first-line",
        "code-in-a-list",
        "code-in-a-quote",
        "tab-in-a-quote",
        "code-in-a-list-item",
        "list",
    ],
)
def test_an_import_indented_like_code_is_not_relied_on(repo: Path, text: str):
    """The last one is a real import. Doubt costs the block a second time; the other mistake would
    leave Claude Code without the rules."""
    (repo / "CLAUDE.md").write_text(text)
    _adopt(repo)
    assert BLOCK.owns((repo / "CLAUDE.md").read_text())


@pytest.mark.parametrize("line", ["- @AGENTS.md", "   @AGENTS.md", "> @AGENTS.md"])
def test_an_import_that_is_plainly_one_counts(repo: Path, line: str):
    (repo / "CLAUDE.md").write_text(f"# Mine\n\n{line}\n")
    _adopt(repo)
    assert (repo / "CLAUDE.md").read_text() == f"# Mine\n\n{line}\n"


@pytest.mark.parametrize(
    "text",
    [
        "<pre>\n@AGENTS.md\n</pre>\n",
        "<code>\n@AGENTS.md\n</code>\n",
        "`x`@AGENTS.md\n",
        "<!-- x -->@AGENTS.md\n",
        "<!--\n@AGENTS.md\n",
    ],
    ids=["pre", "code", "glued-to-a-code-span", "glued-to-a-comment", "open-comment"],
)
def test_html_code_and_what_is_glued_to_it_are_no_import(repo: Path, text: str):
    (repo / "CLAUDE.md").write_text(f"# Mine\n\n{text}")
    _adopt(repo)
    assert BLOCK.owns((repo / "CLAUDE.md").read_text())


def test_a_folder_in_the_place_of_a_rules_file_is_a_missing_one(repo: Path):
    _adopt(repo)
    (repo / "AGENTS.md").unlink()
    (repo / "AGENTS.md").mkdir()
    assert next(r.state for r in rules_status(repo) if r.path == "AGENTS.md") == MISSING


def test_a_cursor_rule_binds_by_its_frontmatter_alone(repo: Path):
    _adopt(repo, "--agents", "cursor")
    rule = repo / ".cursor/rules/ddflow.mdc"
    text = rule.read_text().replace("alwaysApply: true", "alwaysApply: false", 1)
    rule.write_text(text + "\nalwaysApply: true\n")
    state = next(r.state for r in rules_status(repo) if r.path == ".cursor/rules/ddflow.mdc")
    assert state == NOT_BINDING
    rule.write_text(
        text.replace("alwaysApply: false", "alwaysApply: true  # for every task") + "\nmore\n"
    )
    state = next(r.state for r in rules_status(repo) if r.path == ".cursor/rules/ddflow.mdc")
    assert state == STALE
