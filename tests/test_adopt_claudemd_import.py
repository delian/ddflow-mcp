"""Claude Code reads AGENTS.md by itself only while no CLAUDE.md exists, and follows an `@AGENTS.md`
import in one. So adopt's CLAUDE.md imports AGENTS.md (Badopt-claudemd-no-agents-import), and a
CLAUDE.md that imports it does not hold the managed block a second time (Badopt-block-twice-via-import).
https://code.claude.com/docs/en/memory#agents-md
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.services.adopt import BLOCK, project_section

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


@pytest.mark.parametrize("line", ["@AGENTS.md", "@./AGENTS.md", "Read @AGENTS.md first."])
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
    run_cli(repo, "adopt", "--agents", "claude")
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
