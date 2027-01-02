"""Documentation check core (B-docscheck-core): identifiers, flags, commands, links and
anchors a document names against the tree.

The failing-first fixture is this repository's README as of commit 7a397be, the day
before its catch-up: three lines of it, verbatim, whose drift the check must find.
"""

import contextlib
import os
import re
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from ddflow.services import docscheck as D

# README.md@7a397be, verbatim (table row 172, the TOC entry 207, lines 2627-2628). The
# heading the TOC entry names sat INSIDE a ```console sample there, so on GitHub it was
# never a heading: a broken anchor.
OLD_README = """\
# ddflow

- [The rules, and where each came from](#the-rules-and-where-each-came-from)
- [Reviewers](#reviewers)

## Reviewers

| **find out if we're going in circles** | `ddflow loops` | `ddflow_loops` |
| **record a lesson / decision / research / bug** | `ddflow lesson add` · `decision add` · `research` · `bug found\\|fixed` | `ddflow_lesson_add` · `ddflow_decision_add` · `ddflow_research` · `ddflow_bug_*` |

```console
$ ddflow workflow
# The workflow this project runs

## The rules, and where each came from

  gates.require_outcome                  True              [default]
```

- the **AGENTS.md / CLAUDE.md sections** `ddflow setup` writes, plus each agent's native
  rules file — the client re-reads its own rules, so this is the durable channel;
"""

FIXED_README = (
    OLD_README.replace("`ddflow_research`", "`ddflow_research_add`")
    .replace("`ddflow setup` writes", "`ddflow_setup` writes")
    .replace("## Reviewers\n\n|", "## Reviewers\n\n## The rules, and where each came from\n\n|")
    .replace("\n## The rules, and where each came from\n\n  gates", "\n  gates")
)

CODE = """\
import argparse

def build():
    s = argparse.ArgumentParser().add_subparsers()
    for name in ("loops", "workflow", "lesson", "decision", "research", "bug"):
        s.add_parser(name).add_argument("--reason")

TOOLS = ["ddflow_loops", "ddflow_lesson_add", "ddflow_decision_add", "ddflow_research_add",
         "ddflow_bug_found", "ddflow_setup"]
"""
PYPROJECT = '[project]\nname = "x"\n[project.scripts]\nddflow = "x:main"\n'


def repo_with(tmp_path: Path, readme: str, **extra: str) -> Path:
    files = {"README.md": readme, "x.py": CODE, "pyproject.toml": PYPROJECT, **extra}
    for name, text in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def found(report):
    return sorted((f.kind, f.ref) for f in report.findings)


def test_old_readme_yields_exactly_the_three_drifts(tmp_path):
    report = D.check_docs(repo_with(tmp_path, OLD_README))
    assert found(report) == [
        ("anchor", "#the-rules-and-where-each-came-from"),
        ("command", "ddflow setup"),
        ("identifier", "ddflow_research"),
    ]


def test_the_fixed_readme_is_clean(tmp_path):
    report = D.check_docs(repo_with(tmp_path, FIXED_README))
    assert report.clean, found(report)
    assert report.checked["docs"] == ["README.md"]
    assert report.checked["anchors"] == 2


def test_trailing_punctuation_on_a_flag_does_not_hit(tmp_path):
    readme = "Pass `--reason,` or `--reason.` or `--reason`; see `--reason=why`.\n"
    assert D.check_docs(repo_with(tmp_path, readme)).clean


def test_a_missing_flag_is_found(tmp_path):
    report = D.check_docs(repo_with(tmp_path, "Use `--nonesuch`.\n"))
    assert found(report) == [("flag", "--nonesuch")]


def test_links_and_anchors(tmp_path):
    readme = (
        "[ok](docs/a.md#second-part) [gone](docs/missing.md) [bad](docs/a.md#nope)\n"
        "[web](https://example.com/x#y) [self](#top-title) [dup](docs/a.md#second-part-1)\n"
        "`[not](a-link.md)`\n\n```md\n[fenced](nothing.md)\n```\n\n# Top title\n"
    )
    a = "# A\n\n## Second part\n\n## Second part\n\n```\n## in a fence\n```\n"
    report = D.check_docs(repo_with(tmp_path, readme, **{"docs/a.md": a}))
    assert found(report) == [("anchor", "docs/a.md#nope"), ("link", "docs/missing.md")]


def test_slug_follows_github():
    assert D.slugify("The `rules`, and *where* it came") == "the-rules-and-where-it-came"
    assert D.slugify("Phase 160 — the drafter") == "phase-160--the-drafter"
    assert D.anchors_of("# A\n## A\n## A\n") == {"a", "a-1", "a-2"}


def test_history_docs_are_excluded_and_the_doc_set_is_a_parameter(tmp_path):
    root = repo_with(
        tmp_path, "ok\n", **{"CHANGELOG.md": "`ghost_name`\n", "docs/n.md": "`ghost_two`\n"}
    )
    assert sorted(D.check_docs(root).checked["docs"]) == ["README.md", "docs/n.md"]
    assert found(D.check_docs(root)) == [("identifier", "ghost_two")]
    assert found(D.check_docs(root, docs=["CHANGELOG.md"])) == [("identifier", "ghost_name")]
    assert D.check_docs(root, doc_exclude=["docs/**", "CHANGELOG*"]).clean


def test_paths_are_notes_with_an_ignore_list(tmp_path):
    readme = "See `out/records.jsonl` and `x.py` and `runtime/state.db`.\n"
    root = repo_with(tmp_path, readme)
    report = D.check_docs(root)
    assert report.clean
    assert [n.ref for n in report.notes] == ["out/records.jsonl", "runtime/state.db"]
    assert D.check_docs(root, ignore_paths=["out/**", "runtime/*"]).notes == []


def test_ignore_names_and_dotted_names(tmp_path):
    readme = "`ddflow_other` `x.build` `x.gone` `example.com` `a_b.py`\n"
    root = repo_with(tmp_path, readme)
    assert found(D.check_docs(root)) == [("identifier", "ddflow_other"), ("identifier", "x.gone")]
    assert found(D.check_docs(root, ignore_names=["ddflow_*", "x.gone"])) == []


def test_the_digest_is_stable_and_follows_the_report(tmp_path):
    root = repo_with(tmp_path, OLD_README)
    first = D.check_docs(root)
    assert first.digest == D.check_docs(root).digest
    (root / "README.md").write_text(FIXED_README, encoding="utf-8")
    assert D.check_docs(root).digest != first.digest


def test_a_directory_that_is_not_a_repository_cannot_answer(tmp_path):
    with pytest.raises(OSError):
        D.check_docs(tmp_path)


#: `check_docs(README.md)` may cost this many times one plain pass over the same files, measured in
#: the same process just before it: 3x the ratio of ~1.2 on an idle host, whatever the size of the
#: repository. The reference must read what the checker reads. A small text of its own stays in the
#: cache of a core and ran at full speed beside a checker that a busy host's shared memory slowed 2.5
#: times, so the ratio passed its budget with nothing wrong (B8a6d7d8acb).
RUNTIME_RATIO = 3.6
RUNTIME_ATTEMPTS = 3  #: contention comes and goes: the best of a few ratios is the cost
_REF_TEXT = (
    "def some_function(arg_one, arg_two):  # a --flag\n    return arg_one + arg_two\n" * 160_000
)


def _cpu() -> float:
    """CPU seconds of this process and of the children it waited for (`git ls-files`)."""
    t = os.times()
    return t.user + t.system + t.children_user + t.children_system


def _cost(fn):
    """(CPU seconds ``fn`` spent, its result). CPU, not wall: the budget guards the
    checker's own cost, and at CI load (average ~180 on 192 threads) a wall clock also
    counts the time the process waited for a core (B4d5ffa0b90)."""
    start = _cpu()
    result = fn()
    return _cpu() - start, result


def _one_pass(root: Path) -> set[str]:
    """The words of every file the checker may look into: read, decode, one scan."""
    words: set[str] = set()
    for path in D._tree(root):
        if not D.is_state(path) and (root / path).stat().st_size <= D._MAX_CODE_BYTES:
            text = (root / path).read_bytes().decode("utf-8", "ignore")
            words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    return words


def _reference_cost(root: Path) -> float:
    spent, words = _cost(lambda: _one_pass(root))
    assert len(words) > 10_000, "the reference read nothing"
    return spent


def test_runtime_on_this_repositorys_readme():
    root = Path(__file__).resolve().parents[1]
    ratios, seconds = [], []
    for _ in range(RUNTIME_ATTEMPTS):
        reference = _reference_cost(root)
        spent, report = _cost(lambda: D.check_docs(root, docs=["README.md"]))
        ratios.append(spent / reference)
        seconds.append(spent)
        if ratios[-1] < RUNTIME_RATIO:
            break
    assert min(ratios) < RUNTIME_RATIO, (
        f"check_docs(README.md) cost {min(ratios):.1f}x the reference workload "
        f"({seconds[ratios.index(min(ratios))]:.2f}s of CPU); budget {RUNTIME_RATIO}x"
    )
    assert report.checked["identifiers"] > 50


def test_the_readme_budget_does_not_charge_time_spent_waiting_for_a_core(monkeypatch):
    """The runtime test itself, with the checker descheduled for far longer than it
    runs: a sleep passes wall time and no CPU, as waiting for a core under load does."""
    real = D.check_docs

    def descheduled(*args, **kwargs):
        time.sleep(2.5)
        return real(*args, **kwargs)

    monkeypatch.setattr(D, "check_docs", descheduled)
    test_runtime_on_this_repositorys_readme()


def test_the_flags_of_a_text_cost_little_beside_its_words():
    """The pattern was tried at every character of every tracked file: half the checker's cost, which
    grew with the repository until a loaded host was over the budget (B6e843fbbed)."""
    shares = []
    for _ in range(RUNTIME_ATTEMPTS):
        words, _ = _cost(lambda: D._WORD.findall(_REF_TEXT))
        flags, _ = _cost(lambda: D._CORPUS_FLAG.findall(_REF_TEXT))
        shares.append(flags / max(words, 0.01))
    assert min(shares) < 0.6, shares


@pytest.mark.parametrize(
    ("text", "flags"),
    [
        ("--a", ["--a"]),
        ("x --dry-run, (--json) `--no-x-`", ["--dry-run", "--json", "--no-x"]),
        ("a--b _--c ---d 9--e", []),
        ("----f --9 --G --", []),
        ("\n--g\n--", ["--g"]),
        ("é--h", []),
        ("--i--j", ["--i--j"]),
    ],
)
def test_which_flags_a_text_spells(text, flags):
    assert D._CORPUS_FLAG.findall(text) == flags


def test_the_reference_is_slowed_by_what_slows_the_checker(monkeypatch):
    """A host where each file of the tree costs more, the checker's and the reference's alike: the
    budget holds. With a reference that reads no file it did not (B8a6d7d8acb)."""
    real = Path.stat

    def slow(self, **kwargs):
        sum(range(12_000))
        return real(self, **kwargs)

    monkeypatch.setattr(Path, "stat", slow)
    test_runtime_on_this_repositorys_readme()


@pytest.mark.parametrize("burnt, held", [(0.5, False), (0.0, True)])
def test_the_readme_budget_catches_a_checker_that_became_quadratic(monkeypatch, burnt, held):
    """It is the work of the checker that breaks the budget: one that does nothing keeps it."""
    report = types.SimpleNamespace(checked={"identifiers": 51})

    def checker(*_args, **_kwargs):
        start = _cpu()
        while _cpu() - start < burnt:  # a sleep-free busy loop: CPU seconds, whatever the load
            pass
        return report

    monkeypatch.setattr(D, "check_docs", checker)
    monkeypatch.setattr(sys.modules[__name__], "_reference_cost", lambda _root: 0.05)
    with contextlib.nullcontext() if held else pytest.raises(AssertionError, match="reference"):
        test_runtime_on_this_repositorys_readme()


def test_the_budget_charges_the_cpu_of_a_child_it_waited_for():
    """`check_docs` runs `git ls-files`: its CPU is the checker's cost too."""
    burn = [sys.executable, "-c", "sum(range(2 * 10**7))"]
    spent, _ = _cost(lambda: subprocess.run(burn, check=True))
    assert spent > 0.1, f"a CPU-bound child was charged {spent:.2f}s"


def test_a_named_document_that_cannot_be_read_is_not_a_clean_report(tmp_path):
    root = repo_with(tmp_path, "ok\n")
    with pytest.raises(OSError, match=r"TYPO\.md"):
        D.check_docs(root, docs=["TYPO.md"])


def test_anchor_forms(tmp_path):
    readme = (
        "[a](#my-anchor) [b](#MyAnchor) [c](#setext-title) [d](#sub) [e](#ghost)\n\n"
        '<a name="MyAnchor"></a>\n\nSetext title\n============\n\nSub\n---\n\n'
        "- item\n---\n\nFoo bar\nbaz\n===\n[f](#foo-bar-baz)"
    )
    report = D.check_docs(repo_with(tmp_path, readme))
    assert found(report) == [("anchor", "#ghost"), ("anchor", "#my-anchor")]


def test_a_short_fence_inside_a_long_one_is_code(tmp_path):
    readme = "````\n```\n`ghost_in_code` [x](nothing.md)\n```\n````\n\n`ghost_after`\n"
    assert found(D.check_docs(repo_with(tmp_path, readme))) == [("identifier", "ghost_after")]


def test_footnotes_and_emphasised_setext_headings(tmp_path):
    readme = (
        "[^1]: See the [install](docs/a.md) page.\n[ref]: docs/a.md#second-part\n"
        '[bad]: docs/gone.md\n[lic]: LICENSEX "title"\n\n**Install**\n===\n\n[i](#install)\n'
    )
    report = D.check_docs(repo_with(tmp_path, readme, **{"docs/a.md": "## Second part\n"}))
    assert found(report) == [("link", "LICENSEX"), ("link", "docs/gone.md")]


def test_odd_but_valid_links_and_one_letter_flags(tmp_path):
    readme = "[p](docs/a_(b).md) [q](docs/a%23b.md) [r](docs/a%23b.md#top) `--x`\n"
    extra = {"docs/a_(b).md": "# T\n", "docs/a#b.md": "# Top\n", "y.py": 'add("--x")\n'}
    assert D.check_docs(repo_with(tmp_path, readme, **extra)).clean


def test_a_checked_document_is_never_its_own_evidence(tmp_path):
    root = repo_with(tmp_path, "ok\n", **{"design.txt": "`widgetFactory` and `--only-here`\n"})
    assert found(D.check_docs(root, docs=["design.txt"])) == [
        ("flag", "--only-here"),
        ("identifier", "widgetFactory"),
    ]
    # without `p not in docs` the .txt page would feed the corpus its own names
    assert D.anchors_of("Some text\n***\nHeading\n-------\n") == {"heading"}
    assert D.anchors_of("A\n*-*\nB\n===\n") == {"a---b"}


def test_suffixed_slugs_that_collide_are_bumped_like_github():
    assert D.anchors_of("# Foo\n# Foo\n# Foo 1\n") == {"foo", "foo-1", "foo-1-1"}
    assert D.anchors_of("# Foo-1\n# Foo\n# Foo\n") == {"foo-1", "foo", "foo-2"}

    assert D.anchors_of('<a name="foo"></a>\n# Foo\n# Foo\n') == {"foo", "foo-1"}


def test_bare_artifact_filenames_are_path_notes_not_identifiers(tmp_path):
    readme = "Writes `results.parquet`, `logo.jpg` and `notes.ipynb`.\n"
    report = D.check_docs(repo_with(tmp_path, readme))
    assert report.clean
    assert [n.ref for n in report.notes] == ["logo.jpg", "notes.ipynb", "results.parquet"]


def test_an_indented_fence_under_a_list_item_is_code(tmp_path):
    readme = "1. Configure:\n\n    ```\n    `ghost_in_list` [x](nothing.md)\n    ```\n\n2. Done `ghost_after`\n"
    assert found(D.check_docs(repo_with(tmp_path, readme))) == [("identifier", "ghost_after")]
