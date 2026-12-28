"""Selected ci selects the tests that READ a changed file (GM-test-reads-index).

Selection followed Python imports, so a change to a doc, a template or the README selected no
test: two red mains came through that (a driver doc without its packaged copy, the README's
line budget). A static index (ast, no run) lists the repository paths each test reads, and a
changed path selects the tests that read it.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import testscope as TSC
from ddflow.services import testselect as TS
from ddflow.services.ci import testscope_reads as TR

ROOT = Path(__file__).resolve().parents[1]

#: It reads every test source to replay past incidents of the selector, so any test edit would wake
#: it; what it checks changes with the selector, which its imports reach (B0653773d7c).
SLOW_SCAN = "indexes every test to replay past incidents; about 25 s on every test edit, which rarely changes it"


def _write(tmp: Path, rel: str, text: str) -> str:
    path = tmp / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return rel


def _reads(tmp: Path, source: str, rel: str = "tests/test_x.py") -> TR.TestReads:
    _write(tmp, rel, source)
    return TR.reads_of(source, rel)


def _hits(reads: TR.TestReads, changed: str) -> bool:
    return TR.matches(reads, changed) is not None


# ---- what a test source reads, statically ---------------------------------------------------


def test_a_root_join_names_the_file_it_reads(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_a():\n"
        '    (ROOT / "docs" / "guide" / "x.md").read_text()\n',
    )
    assert _hits(r, "docs/guide/x.md") and not _hits(r, "docs/guide/y.md")


def test_a_path_string_joined_in_one_piece_and_through_a_name(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).parent.parent\n"
        'REL = "ddflow/templates/default.toml"\n'
        "def test_a():\n"
        "    (ROOT / REL).read_text()\n",
    )
    assert _hits(r, "ddflow/templates/default.toml")


def test_a_parametrized_and_a_looped_name_read_every_value(tmp_path):
    r = _reads(
        tmp_path,
        "import pytest\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        '@pytest.mark.parametrize("rel", ["a/one.md", "a/two.md"])\n'
        "def test_a(rel):\n"
        "    (ROOT / rel).read_text()\n"
        "def test_b():\n"
        '    for p in ("b/three.md", "b/four.md"):\n'
        "        (ROOT / p).read_text()\n",
    )
    for path in ("a/one.md", "a/two.md", "b/three.md", "b/four.md"):
        assert _hits(r, path), path


def test_a_directory_read_selects_what_is_below_it_and_a_glob_what_it_matches(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_a():\n"
        '    list((ROOT / "docs" / "guide").glob("*.md"))\n'
        '    list(ROOT.glob("ddflow/templates/prompts/**/*.md"))\n',
    )
    assert _hits(r, "docs/guide/anything.md")
    assert _hits(r, "ddflow/templates/prompts/help/gates.md")
    assert not _hits(r, "docs/other/anything.md")


def test_a_run_time_tail_reads_the_directory_it_is_joined_to(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_a(kind):\n"
        '    (ROOT / "baselines" / f"{kind}.toml").read_text()\n',
    )
    assert _hits(r, "baselines/ble001.toml") and not _hits(r, "other/ble001.toml")


def test_open_os_path_join_joinpath_and_path_calls_count(tmp_path):
    r = _reads(
        tmp_path,
        "import os\n"
        "from pathlib import Path\n"
        "def test_a():\n"
        '    open("one/a.txt")\n'
        '    os.path.join("two", "b.txt")\n'
        '    Path("three").joinpath("c.txt")\n'
        '    Path("four/d.txt").read_text()\n',
    )
    for path in ("one/a.txt", "two/b.txt", "three/c.txt", "four/d.txt"):
        assert _hits(r, path), path


def test_a_literal_naming_an_existing_style_path_counts_and_prose_does_not(tmp_path):
    r = _reads(
        tmp_path,
        "def test_a(run):\n"
        '    run("docs/ddflow/drivers/implement-phase.md")\n'
        '    assert "see the docs for details" in "see the docs for details"\n',
    )
    assert _hits(r, "docs/ddflow/drivers/implement-phase.md")
    assert not _hits(r, "details")


def test_a_snapshot_test_reads_its_snapshot_file(tmp_path):
    r = _reads(
        tmp_path, "def test_a(snapshot):\n    assert 1 == snapshot\n", "tests/golden/test_g.py"
    )
    assert _hits(r, "tests/golden/__snapshots__/test_g.ambr")


def test_a_bare_top_directory_is_not_a_read_worth_selecting_by(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_a():\n"
        '    list((ROOT / "ddf'
        'low").rglob("*.py"))\n'
        '    list((ROOT / "tests").iterdir())\n',
    )
    assert not _hits(r, "ddflow/api/x.py") and not _hits(r, "tests/test_y.py")


def test_an_annotated_root_a_from_os_import_path_join_and_a_root_file_are_read(tmp_path):
    r = _reads(
        tmp_path,
        "from os import path\n"
        "from pathlib import Path\n"
        "ROOT: Path = Path(__file__).resolve().parents[1]\n"
        "def test_a():\n"
        '    (ROOT / "docs" / "annotated.md").read_text()\n'
        '    path.join("from-os", "join.txt")\n'
        '    (ROOT / "LICENSE").read_text()\n'
        '    with (ROOT / "docs" / "opened.md").open() as f:\n'
        "        f.read()\n",
    )
    for changed in ("docs/annotated.md", "from-os/join.txt", "LICENSE", "docs/opened.md"):
        assert _hits(r, changed), changed
    assert not _hits(r, "LICENSE/other") and not _hits(r, "ddflow/x.py")


def test_unparsable_source_reads_nothing_instead_of_failing():
    assert TR.reads_of("def (:\n", "tests/test_bad.py") == TR.TestReads()


# ---- the selection --------------------------------------------------------------------------


def _select(tmp: Path, changed: list[str], tests: list[str], **kw):
    return TS.select(
        tmp,
        "main",
        changed=changed,
        listed=sorted({*changed, *tests}),
        idents={},
        membership=[],
        phrases={},
        **kw,
    )


def test_a_docs_change_selects_the_tests_that_read_it_and_says_which_path(tmp_path):
    _write(tmp_path, "docs/guide/x.md", "x\n")
    _write(tmp_path, "docs/guide/nobody.md", "y\n")
    reader = _write(
        tmp_path,
        "tests/test_reader.py",
        "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
        'def test_a():\n    (ROOT / "docs/guide/x.md").read_text()\n',
    )
    other = _write(tmp_path, "tests/test_other.py", "def test_b():\n    assert True\n")
    sel = _select(tmp_path, ["docs/guide/x.md"], [reader, other], reads=True)
    assert [t.path for t in sel.tests] == [reader]
    assert sel.tests[0].reason == "reads docs/guide/x.md"
    assert _select(tmp_path, ["docs/guide/nobody.md"], [reader, other], reads=True).tests == []


def test_the_layer_is_off_unless_asked_so_existing_selections_do_not_change(tmp_path):
    _write(tmp_path, "docs/guide/x.md", "x\n")
    reader = _write(
        tmp_path,
        "tests/test_reader.py",
        'def test_a(run):\n    run("docs/guide/x.md")\n',
    )
    assert _select(tmp_path, ["docs/guide/x.md"], [reader]).tests == []


def test_a_path_read_by_more_tests_than_the_fan_out_cap_keeps_the_closest_and_reports_the_rest(
    tmp_path,
):
    _write(tmp_path, "docs/guide/x.md", "x\n")
    readers = [
        _write(
            tmp_path,
            f"tests/test_r{i:02d}.py",
            'def test_a(run):\n    run("docs/guide/x.md")\n',
        )
        for i in range(5)
    ]
    sel = _select(tmp_path, ["docs/guide/x.md"], readers, reads=True, max_files=3)
    assert len(sel.tests) == 3
    assert len(sel.cut) == 2 and all(c.reason.endswith("over the fan-out cap)") for c in sel.cut)


def test_the_knob_defaults_on_and_the_limits_carry_it_to_the_selector():
    cfg = Config()
    assert cfg.gates.unit_tests_reads_index == "on"
    assert TSC.limits(cfg)["reads"] is True
    cfg.gates.unit_tests_reads_index = "off"
    assert TSC.limits(cfg)["reads"] is False


# ---- this repository, the incidents ---------------------------------------------------------


def _repo_tests() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").rglob("test_*.py"))


@pytest.fixture(scope="module")
def repo_index(tmp_path_factory):
    return TR.build(ROOT, _repo_tests(), cache=tmp_path_factory.mktemp("reads") / "reads.json")


def test_a_driver_doc_change_selects_the_two_tests_that_broke_main(repo_index):
    found = TR.readers(repo_index, ["ddflow/templates/drivers/implement-phase.md"], cap=100)[0]
    assert "tests/test_verify_docs.py" in found
    assert "tests/test_tier_hint.py" in found


def test_a_readme_change_selects_the_readme_budget_test(repo_index):
    found = TR.readers(repo_index, ["README.md"], cap=100)[0]
    assert "tests/test_readme_split.py" in found


def test_a_docs_file_nobody_reads_selects_nothing(repo_index):
    nobody = "docs/zz-nobody" + "-reads-this.md"  # spelt in two pieces: this file does not read it
    found, _cut = TR.readers(repo_index, [nobody], cap=100)
    assert found == {}


def test_the_index_is_cached_by_test_digest_and_a_warm_build_is_fast(tmp_path):
    cache = tmp_path / "reads.json"
    TR.build(ROOT, _repo_tests(), cache=cache)
    start = time.monotonic()
    again = TR.build(ROOT, _repo_tests(), cache=cache)
    assert time.monotonic() - start < 2.0
    assert len(again) > 100


def _replayed(expected: list[str]) -> list[str]:
    """The ``expected`` readers among a sample of the repository's other tests."""
    return sorted({*expected, *_repo_tests()[::25]})


def test_the_selector_replay_reads_a_sample_of_the_tests():
    """B62467afd47: the graph of every test, built four times, passed the 420 s limit."""
    few = _replayed(["tests/test_verify_docs.py"])
    assert "tests/test_verify_docs.py" in few and 10 < len(few) < len(_repo_tests()) / 10


def test_the_real_selector_picks_the_three_incident_tests_for_a_docs_template_or_readme_change():
    for changed, expected, said in (
        (  # data inside the package: the nearer route, by the path a test spells, is the reason kept
            "ddflow/templates/drivers/implement-phase.md",
            ["tests/test_verify_docs.py", "tests/test_tier_hint.py"],
            "names data file",
        ),
        ("README.md", ["tests/test_readme_split.py"], "reads"),
    ):
        # the readers among a sample of the others: the graph of every test, four times over, took
        # 150 s and passed 420 s on a busy host (B62467afd47)
        listed = [*_replayed(expected), changed]
        sel = TS.select(
            ROOT,
            "main",
            changed=[changed],
            listed=listed,
            idents={},
            membership=[],
            phrases={},
            reads=True,
        )
        picked = {t.path: t.reason for t in sel.tests}
        for test in expected:
            assert picked.get(test) == f"{said} {changed}", (changed, test)
        # the reads index finds each of them by itself, whichever reason the selection keeps
        found, cut = TR.readers(TR.build(ROOT, expected), [changed], cap=0)
        assert found == dict.fromkeys(expected, f"reads {changed}") and not cut, changed
        without = TS.select(
            ROOT, "main", changed=[changed], listed=listed,
            idents={}, membership=[], phrases={},
        )  # fmt: skip
        assert not any(t.reason.startswith("reads ") for t in without.tests)


def test_the_most_specific_read_is_the_one_a_change_meets(tmp_path):
    r = _reads(
        tmp_path,
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_a():\n"
        '    list((ROOT / "docs").glob("*"))\n'
        '    (ROOT / "docs" / "guide").read_text()\n'
        '    (ROOT / "docs" / "guide" / "a.md").read_text()\n',
    )
    assert TR.matches(r, "docs/guide/a.md") == "docs/guide/a.md"
    assert TR.matches(r, "docs/guide/b.md") == "docs/guide"


def test_selection_never_creates_the_local_layer_for_its_cache(tmp_path):
    _write(tmp_path, "docs/guide/x.md", "x\n")
    reader = _write(
        tmp_path, "tests/test_reader.py", 'def test_a(run):\n    run("docs/guide/x.md")\n'
    )
    _select(tmp_path, ["docs/guide/x.md"], [reader], reads=True)
    assert not (tmp_path / ".ddflow").exists()
    (tmp_path / ".ddflow" / "local").mkdir(parents=True)
    _select(tmp_path, ["docs/guide/x.md"], [reader], reads=True)
    assert (tmp_path / TS.READS_CACHE).is_file()
