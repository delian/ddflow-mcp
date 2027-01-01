"""The rules charter leads with the rules that bear on the work and names the rest (B2844e6c547): it
listed the first nine of 58 by the alphabet, the same for every lane."""

from __future__ import annotations

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.core.budget import approx_tokens
from ddflow.services.guidance import charter as CH
from ddflow.services.guidance.record import GuidanceRecord, Scope


def _rule(
    rid: str, title: str, *globs: str, enforcement: str = "advisory", body: str = ""
) -> GuidanceRecord:
    return GuidanceRecord(
        kind="rule",
        id=rid,
        title=title,
        body=body,
        enforcement=enforcement,
        scope=Scope(globs=globs),
    )


def _many(n: int = 50) -> list[GuidanceRecord]:
    return [_rule(f"r-a{i:03}", f"Matter number {i} of the project", "src/**") for i in range(n)]


WORK = CH.Work("Split the big parser module over the size limit", ("src/parse/big.py",))


def _order(rules, work) -> list[str]:
    return [r.id for r in CH.ordered(rules, work)]


def test_the_rules_of_the_work_lead_and_differ_between_items():
    size = _rule("r-size", "Split a file over the size limit into modules", "src/**")
    keys = _rule("r-keys", "Never print a key or a token", "src/**")
    rules = [*_many(), size, keys]
    other = CH.Work("Print the token usage", ("src/log.py",))
    assert _order(rules, WORK)[0] == "r-size" and _order(rules, other)[0] == "r-keys"
    assert "[r-size]" in "\n".join(CH.lines(rules, tokens=120, title_chars=60, work=WORK))


def test_the_order_is_pinned_then_files_then_topic_then_strength():
    rules = [
        _rule("r-1-elsewhere", "Split the big parser module", "docs/**"),
        _rule("r-2-weak", "Something else", "src/**"),
        _rule("r-3-warn", "Something else", "src/**", enforcement="warn"),
        _rule("r-4-topic", "The parser module", "src/**"),
        _rule("r-5-narrow", "Something else", "src/parse/**"),
        _rule("r-6-pinned", "Always", enforcement="block"),
    ]
    want = ["r-6-pinned", "r-5-narrow", "r-4-topic", "r-3-warn", "r-2-weak", "r-1-elsewhere"]
    assert _order(rules, WORK) == want


def test_a_file_leads_then_a_folder_then_a_tree_the_deeper_first():
    rules = [
        _rule("r-a-tree", "Same", "src/**"),
        _rule("r-b-none", "Same"),
        _rule("r-c-deep-tree", "Same", "src/a/b/**"),
        _rule("r-d-folder", "Same", "src/*.py"),
        _rule("r-e-deep-folder", "Same", "src/a/b/*"),
        _rule("r-f-file", "Same", "src/big.py"),
    ]
    work = CH.Work("Other", ("src/big.py", "src/a/b/c.py"))
    want = ["r-f-file", "r-e-deep-folder", "r-d-folder", "r-c-deep-tree", "r-a-tree", "r-b-none"]
    assert _order(rules, work) == want


@pytest.mark.parametrize("tokens", [28, 29, 60, 100, 300, 301, 302, 303])
@pytest.mark.parametrize("title", ["xx", "word " * 200])
def test_the_whole_section_stays_in_its_budget_and_ends_with_names(tokens, title):
    rules = [_rule("r", title, "src/**"), *_many(80)]
    got = CH.lines(rules, tokens=tokens, title_chars=900)
    named = got[-1].count("r-a") + got[-1].count("rules: r,")
    assert "more rules: " in got[-1] and named >= 6
    if tokens >= 100:  # below, the least there is to say is more than that
        size = approx_tokens("\n".join([CH.HEADING, "", CH.LEAD, *got]))
        assert size <= tokens and named > 6, (size, named)


def test_one_rule_is_listed_only_if_the_whole_section_fits():
    rule = _rule("r", "xx")
    whole = "\n".join([CH.HEADING, "", CH.LEAD, "- [r] xx"])
    assert CH.lines([rule], tokens=approx_tokens(whole), title_chars=100) == ["- [r] xx"]
    assert "more rules" in CH.lines([rule], tokens=approx_tokens(whole) - 1, title_chars=100)[0]


def test_without_an_item_strength_and_narrowness_say_nothing_of_files():
    rules = [
        _rule("r-b", "B", "docs/**"),
        _rule("r-c", "C", "src/**", enforcement="warn"),
        _rule("r-a", "A", "src/**"),
    ]
    assert _order(rules, None) == ["r-c", "r-a", "r-b"]


def test_an_item_without_files_is_judged_by_its_words():
    rules = [*_many(3), _rule("r-size", "Split a file over the size limit", "src/**")]
    assert _order(rules, CH.Work("Split the file"))[0] == "r-size"


def test_the_same_budget_names_more_rules_than_titles_alone_did():
    rules = _many(200)
    text = "\n".join(CH.lines(rules, tokens=300, title_chars=100))
    seen = [r.id for r in rules if r.id in text]
    assert len(seen) >= 30, "9 titles and 6 names before"
    assert f" and {200 - len(seen)} more" in text and "ddflow rule list" in text
    assert approx_tokens("\n".join([CH.HEADING, "", CH.LEAD, text])) <= 300


def test_every_rule_is_named_when_there_is_room():
    text = "\n".join(CH.lines(_many(), tokens=1200, title_chars=100))
    assert all(r.id in text for r in _many())


def test_the_brief_of_an_item_asks_with_the_item(repo):
    installed_project(repo)
    for n in range(12):
        run_cli(
            repo,
            "rule",
            "add",
            "--id",
            f"r-a{n:02}",
            "--title",
            f"Matter number {n} of the project",
            "--new",
        )
    run_cli(
        repo,
        "rule",
        "add",
        "--id",
        "r-size",
        "--title",
        "Split a file over the size limit into modules",
        "--new",
    )
    run_cli(repo, "phase", "add", "P1", "--title", "one")
    run_cli(
        repo,
        "task",
        "add",
        "T1",
        "--phase",
        "P1",
        "--title",
        "Split the file over the size limit",
        "--globs",
        "a.py",
    )
    for argv in (("brief", "--item", "T1"), ("brief", "--item", "T1", "--for-agent", "lane-b")):
        code, out, err = run_cli(repo, *argv)
        assert code == 0, err
        rows = [line for line in out.splitlines() if line.startswith("- [r-")]
        assert rows and rows[0].startswith("- [r-size]"), out[:3000]
