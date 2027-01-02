"""A changed template selects the tests that ask for it by its bare name (B-selector-misses-prompt-by-name)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import docsonly, testselect
from ddflow.services.ci import named_reads as NR

ROOT = Path(__file__).resolve().parents[1]
PROMPT = "pkg/templates/prompts/review_user.md"


def _tree(tmp_path: Path, tests: dict[str, str], data: str = PROMPT) -> Path:
    for path, text in {"pkg/__init__.py": "", data: "{{ x }}\n", **tests}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def _select(tree: Path, changed: list[str], **kw) -> dict[str, str]:
    listed = [p.relative_to(tree).as_posix() for p in tree.rglob("*") if p.is_file()]
    args = {"changed": changed, "listed": listed, "idents": {}, "membership": [], "phrases": {}}
    sel = testselect.select(tree, "main", **{**args, "reads": True, **kw})
    return {s.path: s.reason for s in sel.tests}


BY_NAME = 'def test_a():\n    resolve("review_user")\n'


def test_a_template_selects_the_test_that_resolves_it_by_name(tmp_path):
    tree = _tree(tmp_path, {"tests/test_a.py": BY_NAME, "tests/test_b.py": "def test_b(): ...\n"})
    assert _select(tree, [PROMPT]) == {"tests/test_a.py": f"asks for {PROMPT} by its name"}


@pytest.mark.parametrize(
    "text, found",
    [
        ("cases = {'review_user': {}}", True),
        ('NAMES = ["review_system", "review_user"]', True),
        ('"""About review_user."""', False),
        ('resolve("review_user_2")', False),
        ('say("the review_user prompt")', False),
        ("review_user = 1", False),
    ],
)
def test_only_the_whole_text_of_a_literal_is_a_name(tmp_path, text, found):
    tree = _tree(tmp_path, {})
    assert bool(NR.named(tree, [PROMPT], {"tests/test_a.py": text}, 30)) is found


def test_a_name_that_many_tests_hold_is_a_word(tmp_path):
    texts = {f"tests/test_{n}.py": BY_NAME for n in range(3)}
    tree = _tree(tmp_path, texts)
    assert len(NR.named(tree, [PROMPT], texts, 3)) == 3
    assert NR.named(tree, [PROMPT], texts, 2) == {}
    assert _select(tree, [PROMPT], name_max_tests=2) == {}


@pytest.mark.parametrize("path", ["docs/review_user.md", "pkg/review_user.py"])
def test_only_data_of_a_package_is_asked_for_by_name(tmp_path, path):
    """A document is read by its path, and a module is imported: each has its own rule."""
    tree = _tree(tmp_path, {}, data=path)
    assert NR.named(tree, [path], {"tests/test_a.py": BY_NAME}, 30) == {}


def test_it_is_off_with_the_reads_index(tmp_path):
    tree = _tree(tmp_path, {"tests/test_a.py": BY_NAME})
    assert _select(tree, [PROMPT], reads=False) == {}


def test_the_change_that_broke_the_fence_test_selects_it_now():
    tests = {
        p.relative_to(ROOT).as_posix(): p.read_text() for p in (ROOT / "tests").glob("test_*.py")
    }
    found = NR.named(ROOT, ["ddflow/templates/prompts/review_user.md"], tests, 30)
    assert {"tests/test_provenance_fencing.py", "tests/test_prompts.py"} <= set(found)


@pytest.mark.parametrize("index, found", [("on", True), ("off", False)])
def test_a_run_of_a_documents_change_finds_it_too(tmp_path, monkeypatch, index, found):
    """`[gates].inert_change_tier`: a prompt is a document by its ending, and a test still reads it."""
    tree = _tree(tmp_path, {"tests/test_a.py": BY_NAME})
    monkeypatch.setattr(docsonly.GIT, "files", lambda *_a, **_k: ["tests/test_a.py", PROMPT])
    cfg = Config()
    cfg.gates.unit_tests_reads_index = index
    picked, cut = docsonly.tests_reading(cfg, tree, [PROMPT])
    assert picked == ({"tests/test_a.py": f"asks for {PROMPT} by its name"} if found else {})
    assert cut == {}
