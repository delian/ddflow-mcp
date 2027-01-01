"""An unquoted `$(...)` stays a word of the line for the command guard (B1915a5d7f5).

It was dropped before the words were split, so `git -C $(pwd) checkout -- .` read as
`git -C checkout -- .`: the `-C` took `checkout` as its value and the discard of the whole tree
passed. What a substitution says is not on the line; that it is there must be."""

from __future__ import annotations

import pytest
from test_forbidden_discard_paths import _check, repo  # noqa: F401 -- repo: a fixture

from ddflow.services import forbidden as FB


@pytest.mark.parametrize(
    "form", ["$(pwd)", "`pwd`", "x$(pwd)", "$(pwd)/docs/..", "$(echo `pwd`)", "$((1+1))"]
)
@pytest.mark.parametrize(
    "line",
    [
        "git -C {} checkout -- .",
        "git -C {} restore .",
        "git checkout -- {}",
        "git checkout -- README.md {}",
        "git restore README.md {}",
        "git checkout {}",
        "cd {} && git checkout -- events",
        "git -c core.editor={} -C {} checkout -- .",
    ],
)
def test_a_discard_with_an_operand_that_is_not_on_the_line_is_refused(repo, line, form):  # noqa: F811
    found = _check(line.replace("{}", form), repo)
    assert found is not None and found.data_aware, FB._split(line)


@pytest.mark.parametrize(
    "line",
    [
        "git -C $(printf 'x checkout') -- .",
        "git -C $(printf 'x checkout --') .",
        "git -C $(printf 'x checkout .')",
        "git $(echo checkout) -- .",
        "git $(echo checkout --) .ddflow/events",
        "git $(echo checkout) README.md .",
        "git -C docs `echo restore` -- ../.ddflow",
        "git -C $(printf 'x checkout') status -- .",
        "git -C $(printf 'x -C') docs checkout -- .",
        "git -C $(echo . checkout) events",
        "git $(echo checkout) -- -foo",
        "git $(echo reset) --hard",
        "git $(echo clean) -fdx",
        "git $(echo checkout -- .)",
        "git -C x$(echo ' checkout') status",
        "git -C $(pwd) status",
    ],
)
def test_a_subcommand_that_is_not_on_the_line_may_be_the_discard(repo, line):  # noqa: F811
    """The shell splits an unquoted one into several words, so the subcommand can be among them.
    None of 4489 git commands of this project's lanes has one there."""
    found = _check(line, repo)
    assert found is not None and found.data_aware, FB._split(line)
    assert "quote it" in found.message()
    wt = repo.parent / "wt"
    assert _check(line, wt) is not None, "it may name the primary from a worktree as well"


@pytest.mark.parametrize("form", ["$(pwd)", "`pwd`", "<(pwd)"])
def test_the_substitution_is_one_word_and_its_command_is_still_judged(repo, form):  # noqa: F811
    (words, *_rest) = FB._split(f"cmd a {form} b")
    assert words[:2] == ["cmd", "a"] and words[-1] == "b" and len(words) == 4
    assert FB._split(f"cmd a{form}b") == [["cmd", "a$?b"]] or form.startswith("<")
    hidden = form.replace("pwd", "git stash")
    assert _check(f"echo {hidden}", repo).entry == "git stash"


@pytest.mark.parametrize(
    "line",
    [
        "git -C docs checkout -- a.md",
        "git checkout -- README.md",
        "X=$(date) git checkout -- README.md",
        "git checkout -- README.md && echo $(date)",
        "git checkout -- README.md # $(pwd)",
        "git checkout -b x$(date +%s)",
        "git commit -m $(date)",
        'git -C "$(pwd)" status --short',
        'git -C "$(pwd)" log --oneline -- .',
        "git log $(git rev-parse HEAD) -- .",
        "git show `git rev-parse HEAD`:README.md",
        "git -C $D diff",
        "git --version",
        "git",
        "echo $(pwd) `date` $((1+1))",
        "diff <(git show HEAD:README.md) README.md",
        "for f in $(git ls-files); do echo $f; done",
        "if $(true); then echo a; fi",
    ],
)
def test_what_loses_nothing_still_passes(repo, line):  # noqa: F811
    assert _check(line, repo) is None, FB._split(line)


@pytest.mark.parametrize(
    "line, entry",
    [
        ("rm -rf $(pwd)/.ddflow", "rm -rf .ddflow"),
        ("rm -rf `pwd`/.ddflow/events", "rm -rf .ddflow"),
        ("git stash $(echo push)", "git stash"),
        ("git push $(git remote) main", "git push"),
        ("git clean -fd -- $(echo docs)", "clean"),
        ("git clean -fd -- docs `echo .`", "clean"),
        ("git reset --hard $(git rev-parse HEAD~1)", "git reset --hard"),
        ("pytest $(ls tests)", "pytest"),
        ("uv run pytest $(git diff --name-only) -q", "pytest"),
    ],
)
def test_what_was_refused_stays_refused(repo, line, entry):  # noqa: F811
    found = _check(line, repo)
    assert found is not None and found.entry.startswith(entry), (found, FB._split(line))


@pytest.mark.parametrize("form", ["$(true)", "`true`"])
def test_a_quote_behind_it_ends_where_the_shell_ends_it(repo, form):  # noqa: F811
    """With a lone `$` in its place the quote would read as `$'...'`, whose `\\'` ends nothing."""
    assert _check(f"echo {form}'\\'; git stash; echo 'x'", repo).entry == "git stash"
    assert _check(f"echo {form}'a; git stash'", repo) is None


@pytest.mark.parametrize("line", ["cd - && git checkout -- events", "pushd - ; git restore events"])
def test_the_previous_folder_is_not_known(repo, line):  # noqa: F811
    """The second half of the bug: already read so, and it stays so."""
    assert _check(line, repo) is not None
