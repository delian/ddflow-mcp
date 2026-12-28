"""The shared index is keyed on `FOLD_REV`: code that folds differently must say so, and until it
does it keeps out of the shared index (PS-fold-rev-guard)."""

from __future__ import annotations

import shutil
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from ddflow.adapters import git as G
from ddflow.infra import store as S
from ddflow.infra.store import _fingerprint as FP
from ddflow.infra.store import _fold_sources as FS

ROOT = Path(__file__).resolve().parents[1]
#: Its input is source files, so no import closure can select it.
ALWAYS = True
TOOL = types.ModuleType("fold_rev_tool")
TOOL.__file__ = str(ROOT / "scripts/ci/fold-rev")
SourceFileLoader("fold_rev_tool", str(ROOT / "scripts/ci/fold-rev")).exec_module(TOOL)
HANDLER = "ddflow/core/model_handlers.py"


#: What of the package these tests edit: `_edit` writes nowhere else.
EDITED = ("core", "infra", "templates")


@pytest.fixture
def tree(tmp_path):
    """The package's source, recorded: the directories these tests edit are copies, the others are
    links to the real ones (copying all 3400 files was nearly all this module cost)."""
    (tmp_path / "ddflow").mkdir()
    for real in sorted((ROOT / "ddflow").iterdir()):
        here = tmp_path / "ddflow" / real.name
        if real.name in EDITED:
            shutil.copytree(real, here, ignore=shutil.ignore_patterns("__pycache__"))
        elif real.name != "__pycache__":
            here.symlink_to(real)
    TOOL.write(tmp_path)
    return tmp_path


def _edit(tree: Path, rel: str, text: str) -> None:
    path = tree / rel
    assert Path(rel).parts[1] in EDITED, f"{rel} is a link to the real file here"
    path.write_text(path.read_text("utf-8") + text, "utf-8")


@pytest.fixture
def key(monkeypatch):
    """The index key of the code in a tree."""
    monkeypatch.delenv("DDFLOW_INDEX_KEY", raising=False)

    def of(tree: Path) -> str:
        monkeypatch.setattr(FP, "changed_sources", lambda: FS.changed(tree))
        S.code_fingerprint.cache_clear()
        return S.code_fingerprint()

    yield of
    S.code_fingerprint.cache_clear()


def test_the_fold_is_the_one_fold_rev_was_declared_for():
    found = FS.changed(ROOT)
    assert not found, (
        f"{', '.join(found)} changed. The shared index is keyed on FOLD_REV: run "
        "`scripts/ci/fold-rev accept` when an index would hold the same as before, "
        "`scripts/ci/fold-rev new` when it would not, or when in doubt"
    )


def test_the_record_covers_handlers_parsing_and_projection():
    assert {
        HANDLER,
        "ddflow/core/model.py",
        "ddflow/core/handlers/items.py",
        "ddflow/infra/log/_parse.py",
        "ddflow/infra/log/_read.py",
        "ddflow/infra/store/_projection.py",
        "ddflow/infra/store/_schema.py",
    } <= set(FS.recorded(ROOT))


def test_a_changed_handler_keeps_out_of_the_shared_index_until_it_is_recorded(tree, key):
    shared = key(tree)
    _edit(tree, HANDLER, "\nX = 1\n")
    assert list(FS.changed(tree)) == [HANDLER]
    assert key(tree) != shared
    TOOL.write(tree)
    assert key(tree) == shared


def test_a_new_file_of_the_fold_must_be_recorded_too(tree):
    (tree / "ddflow/core/extra.py").write_text("Y = 1\n")
    _edit(tree, HANDLER, "\nfrom . import extra\n")
    assert list(FS.changed(tree)) == ["ddflow/core/extra.py", HANDLER]


def test_a_handler_module_the_fold_finds_by_itself_keeps_out_of_the_shared_index(tree, key):
    """Nothing imports it by name, so no recorded file changes."""
    shared = key(tree)
    (tree / "ddflow/core/handlers/surprise.py").write_text("SURPRISE_HANDLERS = {}\n")
    assert list(FS.changed(tree)) == ["ddflow/core/handlers/surprise.py"]
    assert key(tree) != shared


def test_a_module_the_log_reader_starts_to_use_must_be_recorded(tree):
    (tree / "ddflow/infra/log/_codec.py").write_text("Z = 1\n")
    _edit(tree, "ddflow/infra/log/_read.py", "\nfrom . import _codec\n")
    assert "ddflow/infra/log/_codec.py" in FS.changed(tree)
    TOOL.write(tree)
    _edit(tree, "ddflow/infra/log/_codec.py", "Z = 2\n")
    assert list(FS.changed(tree)) == ["ddflow/infra/log/_codec.py"]


def test_what_the_fold_loads_lazily_is_covered(tree, key):
    """`records/state.py` is reached through a re-export that no import statement names."""
    shared = key(tree)
    _edit(tree, "ddflow/core/records/state.py", "\nQ = 1\n")
    assert list(FS.changed(tree)) == ["ddflow/core/records/state.py"] and key(tree) != shared


def test_half_a_record_is_not_a_record(tree, key):
    shared = key(tree)
    record = tree / FS.RECORD
    record.write_text("\n".join(record.read_text().splitlines()[:21]) + "\n")
    assert HANDLER in FS.changed(tree) and key(tree) != shared
    record.write_text("")
    assert HANDLER in FS.changed(tree) and key(tree) != shared


@pytest.mark.parametrize("rel", ["ddflow/infra/log/_read.py", "ddflow/templates/events/asks.toml"])
def test_without_a_readable_record_every_file_still_counts(tree, key, rel):
    shared = key(tree)
    (tree / FS.RECORD).write_text("one line without its hash\n")
    before = key(tree)
    _edit(tree, rel, "\n# x\n")
    assert len({shared, before, key(tree)}) == 3


def test_a_source_that_cannot_be_read_is_not_recorded(tree, monkeypatch):
    home, record = tree / "ddflow/infra/store/_fingerprint.py", tree / FS.RECORD
    was = home.read_bytes(), record.read_bytes()
    real = FS.file_hash
    monkeypatch.setattr(FS, "file_hash", lambda p: "" if p.name == "state.py" else real(p))
    with pytest.raises(OSError, match=r"records/state\.py"):
        TOOL.write(tree, new=True)
    assert (home.read_bytes(), record.read_bytes()) == was


def test_a_comment_is_accepted_without_a_rebuild(tree, key):
    before = (
        key(tree),
        TOOL.REV.search((tree / "ddflow/infra/store/_fingerprint.py").read_text())[1],
    )
    _edit(tree, HANDLER, "\n# a remark\n")
    assert (key(tree), TOOL.write(tree)) != before
    assert (key(tree), TOOL.write(tree)) == before


def test_two_branches_that_change_the_result_get_different_keys(
    tree, tmp_path_factory, monkeypatch
):
    other = tmp_path_factory.mktemp("other")
    shutil.copytree(tree / "ddflow", other / "ddflow", symlinks=True)
    mine, theirs = TOOL.write(tree, new=True), TOOL.write(other, new=True)
    assert mine != theirs and FP.FOLD_REV not in (mine, theirs)
    keys = set()
    for rev in (FP.FOLD_REV, mine, theirs):
        monkeypatch.setattr(S, "FOLD_REV", rev)
        S.code_fingerprint.cache_clear()
        keys.add(S.code_fingerprint())
    S.code_fingerprint.cache_clear()
    assert len(keys) == 3


def test_two_branches_that_change_neighbours_in_the_record_merge(tmp_path):
    names = sorted(FS.recorded(ROOT))
    base = dict.fromkeys(names, "0" * 16)
    for who, mark in (("base", ""), ("mine", names[3]), ("theirs", names[4])):
        (tmp_path / who).write_text(
            FS.render({n: who * 4 if n == mark else h for n, h in base.items()})
        )
    r = G.run(tmp_path, "merge-file", "-p", "mine", "base", "theirs")
    assert r.ok and "mine" * 4 in r.out and "theirs" * 4 in r.out


def test_an_install_without_source_uses_the_shared_index(monkeypatch, key, tmp_path):
    recorded = key(ROOT)
    monkeypatch.setattr(FP, "_has_source", lambda: False)
    assert key(tmp_path) == recorded


def test_the_key_did_not_change_with_this_guard(monkeypatch):
    """The value became text; the key, and so everybody's index, stayed."""
    from ddflow import FORMAT_LEVEL
    from ddflow.core import digest as D
    from ddflow.core import textsim

    monkeypatch.delenv("DDFLOW_INDEX_KEY", raising=False)
    monkeypatch.setattr(FP, "changed_sources", dict)
    monkeypatch.setattr(S, "FOLD_REV", "1")
    S.code_fingerprint.cache_clear()
    want = D.hasher(f"{S.SCHEMA}/{1}/{textsim.VERSION}/{FORMAT_LEVEL}".encode()).hexdigest()[:16]
    assert S.code_fingerprint() == want
    S.code_fingerprint.cache_clear()
