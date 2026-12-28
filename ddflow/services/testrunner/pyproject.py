"""What a Python project's manifests say about pytest: declared, parallel, chosen workers.

Read as TEXT, never imported: the question is what the PROJECT's environment will have.
"""

from __future__ import annotations

import configparser
import re
from pathlib import Path, PurePosixPath

from ...adapters import toml as TOML

#: Where a Python project declares what it installs. Read as TEXT, never imported: the
#: question is what the PROJECT's environment will have, and ddflow's own interpreter is
#: a different environment.
_PY_MANIFESTS = (
    "pyproject.toml", "uv.lock", "poetry.lock", "Pipfile", "Pipfile.lock",
    "setup.cfg", "setup.py", "tox.ini",
)  # fmt: skip

_PYTEST = re.compile(r"(?:^|[\s/])(?:py\.test|pytest)(?:\s|$)")

#: A pytest command that has already chosen its workers: `-n N`, `-nauto`,
#: `--numprocesses`, `--dist`, or xdist switched off with `-p no:xdist` -- the last two
#: are how an operator says serial is deliberate, and deliberate is not advised against.
_XDIST_CHOSEN = re.compile(r"(?:^|\s)(?:-n\s*\S|--numprocesses\b|--dist\b|-p\s*no:xdist\b)")


#: A `#` comment in TOML, INI, requirements and Python alike -- at line start or after
#: whitespace, so the `#egg=` fragment of a requirement URL is not taken for one.
_COMMENT = re.compile(r"(?:^|\s)#.*$", re.MULTILINE)

#: Whole package names: `pytest-xdist-foo` is not pytest-xdist, `pytest-cov` is not
#: pytest; `[tool.pytest.ini_options]` IS pytest configuration, so `.` may border it.
_XDIST_NAME = re.compile(r"(?<![\w.-])pytest[-_]xdist(?![\w-])", re.IGNORECASE)
_PYTEST_NAME = re.compile(r"(?<![\w-])pytest(?![\w-])", re.IGNORECASE)


def _manifest_texts(root: Path) -> list[str]:
    """Each Python manifest's text with comments removed: a commented-out dependency is
    not a declared one."""
    names = [*_PY_MANIFESTS, *sorted(p.name for p in root.glob("requirements*.txt"))]
    out = []
    for name in names:
        try:
            out.append(
                _COMMENT.sub("", (root / name).read_text(encoding="utf-8", errors="replace"))
            )
        except OSError:
            continue
    return out


def declares_xdist(root: Path) -> bool:
    """Whether the project's manifests declare pytest-xdist."""
    return any(_XDIST_NAME.search(t) for t in _manifest_texts(root))


def uses_pytest(root: Path) -> bool:
    """Evidence the project's tests run under pytest: its own files, or a manifest naming it."""
    if (root / "conftest.py").is_file() or (root / "pytest.ini").is_file():
        return True
    return any(_PYTEST_NAME.search(t) for t in _manifest_texts(root))


#: pytest's settings files in the order it takes them; the first that has its section wins, and
#: a `pytest.ini` wins even without one.
_INI = (("pytest.ini", "pytest"), (".pytest.ini", "pytest"), ("pyproject.toml", ""),
        ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest"))  # fmt: skip


def _settings(path: Path, section: str) -> dict | None:
    """pytest's settings in ``path``; None when it has none, or cannot be read."""
    try:
        if not section:
            tool = TOML.DEFAULT.read(path).get("tool", {})
            return tool.get("pytest", {}).get("ini_options")
        ini = configparser.ConfigParser(interpolation=None)
        ini.read_string(path.read_text(encoding="utf-8"))
        if ini.has_section(section):
            return dict(ini[section])
        return {} if path.name.endswith("pytest.ini") else None
    except (OSError, ValueError, AttributeError, configparser.Error):
        return None


def testpaths(root: Path) -> tuple[str, ...]:
    """The places the `testpaths` of pytest's settings name in ``root``, their globs expanded as
    pytest does. () when none is declared, when they name the root or a path outside it, and when
    nothing they name exists: pytest searches everywhere then, so no place can be ruled out."""
    found = next((s for f, name in _INI if (s := _settings(root / f, name)) is not None), {})
    said = found.get("testpaths") or ()
    said = said.split() if isinstance(said, str) else said
    paths = tuple(str(PurePosixPath(str(p))) for p in said)
    if any(p == "." or p.startswith("/") or ".." in PurePosixPath(p).parts for p in paths):
        return ()
    return tuple(sorted({f.relative_to(root).as_posix() for p in paths for f in root.glob(p)}))


def runs_pytest_serially(command: str) -> bool:
    return bool(_PYTEST.search(command)) and not _XDIST_CHOSEN.search(command)
