"""B12ec55f54a: settling a conflict in a pin file with Windows line ends rewrote every line of it,
because the file was read with its line ends translated and written back so."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from test_pins_conflict import _block, _conflict

from ddflow.config import Config
from ddflow.services import pins as PN
from ddflow.services import pins_conflict as PC


@pytest.fixture(autouse=True)
def _outside_xdist(monkeypatch):
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


def _crlf(text: str) -> bytes:
    return text.replace("\n", "\r\n").encode()


def _repo(tmp_path: Path, readme: str, regen: str) -> Path:
    """A repository whose recipe runs ``regen`` on the bytes ``t`` of the page, as a generator that
    minds the line ends does; its check is green once no 1 and no 2 is left."""
    code = f"p = open('README.md', 'rb'); t = p.read(); p.close(); {regen}"
    check = "import sys; t = open('README.md', 'rb').read(); sys.exit(b'n 1' in t or b'n 2' in t)"
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow/pins.toml").write_text(
        f'[[pin]]\nname = "t"\nfiles = ["README.md"]\ncheck = ["{sys.executable}", "-c", "{check}"]\n'
        f'regen = ["{sys.executable}", "-c", "{code}"]\n'
    )
    (tmp_path / "README.md").write_bytes(_crlf(readme))
    return tmp_path


WRITE = "t = t.replace(b'n 1', b'n 9').replace(b'n 2', b'n 9'); open('README.md', 'wb').write(t)"
BREAK = "open('README.md', 'wb').write(b'junk'); raise SystemExit(2)"


def test_a_conflict_in_a_generated_block_is_settled_and_the_line_ends_stay(tmp_path):
    page = "intro\n" + _conflict(_block("n 1"), _block("n 2")) + "outro\n"
    repo = _repo(tmp_path, page, WRITE)
    rep = PN.regenerate(repo, Config())
    assert rep.resolved and not rep.problem and not rep.failed
    assert (repo / "README.md").read_bytes() == _crlf(f"intro\n{_block('n 9')}outro\n")


def test_a_conflict_the_generators_decide_keeps_them_too(tmp_path):
    page = _block("good") + _conflict("all n 1 knobs\n", "all n 2 knobs\n") + "outro\n"
    repo = _repo(tmp_path, page, WRITE)
    rep = PN.regenerate(repo, Config())
    assert rep.resolved and not rep.problem
    assert (repo / "README.md").read_bytes() == _crlf(f"{_block('good')}all n 9 knobs\noutro\n")


def test_a_page_put_back_after_a_failed_try_is_the_one_it_was(tmp_path):
    page = _block("good") + _conflict("all n 1 knobs\n", "all n 2 knobs\n") + "outro\n"
    repo = _repo(tmp_path, page, BREAK)
    rep = PN.regenerate(repo, Config())
    assert rep.problem  # the conflict is left to a person
    assert (repo / "README.md").read_bytes() == _crlf(page)


def test_a_conflict_is_one_whatever_its_line_ends():
    page = "intro\n" + _conflict(_block("a"), _block("b")) + "outro\n"
    settled = PC.settle("README.md", _crlf(page).decode())
    assert settled.refused == [] and settled.text is not None
    assert settled.text.encode() == _crlf(f"intro\n{_block('a')}outro\n")
    assert PC.take_side(_crlf(page).decode(), "theirs").encode() == _crlf(
        f"intro\n{_block('b')}outro\n"
    )
