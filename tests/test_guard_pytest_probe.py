"""fix-B-guard-refuses-command-v-pytest: looking pytest up is no test run. `command -v pytest` only
says where it is; it was refused as a whole-suite run (opencode lanes, trial 8 and earlier). Every
line that could RUN the whole suite stays refused, in particular one that executes what the lookup
printed."""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import forbidden as F


def _refused(line: str) -> bool:
    got = F.check(line, Config())
    return got is not None and got.entry == "pytest"


@pytest.mark.parametrize(
    "line",
    [
        "command -v pytest",
        "command -V pytest",
        "command -v py.test",
        "command -v .venv/bin/pytest",
        "command -pv pytest",
        "command -p -v pytest",
        "command -v -- pytest",
        "env command -v pytest",
        "command -v pytest >/dev/null 2>&1",
        "command -v pytest || true; echo $?",
        "command -v pytest && pytest --version",
        "command -v pytest | head -1",
        ">/dev/null command -v pytest",
        "2>/dev/null command -v pytest",
        "command -v pytest >> /dev/null",
        "command -v pytest 2>>/dev/null",
        "command -v pytest &>> /dev/null",
        "command -v pytest >| /dev/null",
        "command -v pytest 2>& 1",
        # the lines lanes really ran
        "command -v python; command -v pytest; python -c 'import pytest; print(pytest.__version__)'",
        "command -v pytest || true; command -v uv || true; ls -l .venv/bin/pytest 2>&1 || true",
        "pytest --version",
        "uv run pytest -V",
        "python -m pytest --version",
    ],
)
def test_looking_pytest_up_or_asking_its_version_is_no_run(line):
    assert not _refused(line)


@pytest.mark.parametrize(
    "line",
    [
        "pytest",
        "pytest -v",
        "pytest -qv",
        "command pytest",
        "command -p pytest",
        "command -- pytest",
        "builtin command pytest",
        "env command pytest",
        "command env -v pytest",
        "command timeout -v 60 pytest",
        "pytest -k command -v",
        "uv run pytest -q -m command -v",
        "command -v pytest; pytest",
        "command -v pytest && uv run pytest -q",
        "command -v pytest || python -m pytest",
        "if command -v pytest >/dev/null; then pytest; fi",
        # the lookup's output is executed
        "$(command -v pytest)",
        "$(command -v pytest) -q",
        "`command -v pytest` -q",
        'x=$(command -v pytest); "$x"',
        "command -v pytest | sh",
        "command -v pytest | cat | sh",
        'sh -c "command -v pytest | sh"',
        "command -v pytest | xargs -I@ @",
        "command -v pytest >> /dev/nullx; sh /dev/nullx",
        "sh -c 'command -v pytest' | sh",
        "command -v pytest > run.sh; sh run.sh",
        "command -v pytest >> run.sh && bash run.sh",
        "command -v pytest | bash -s",
        "command -v pytest | xargs -I{} {}",
        "command -v pytest && $_",
        "read p < <(command -v pytest); $p",
        "eval `command -v pytest`",
        "eval command -v pytest",
        'sh -c "$(command -v pytest)"',
        "bash -c '$(command -v pytest) -q'",
    ],
)
def test_a_line_that_could_run_the_whole_suite_is_still_refused(line):
    assert _refused(line)


# --- B-guard-redirect-hides-whole-suite: a redirect's file is no test target ------------------


@pytest.mark.parametrize(
    "line",
    [
        "pytest > out.log",
        "pytest >out.log",
        "pytest>out.log",
        "pytest >> out.log 2>&1",
        "pytest 2> err.log",
        "pytest 2>&1",
        "pytest 1>&2 -q",
        "pytest &> out.log",
        "pytest >| out.log",
        "pytest < /dev/null",
        "pytest > /dev/null",
        ">out.log pytest",
        "uv run pytest -q > out.log 2>&1",
        "python -m pytest -n 4 > /tmp/x/y.log",
        "pytest -k slow > out.log",
        "pytest <<-EOF",
        "pytest <> /dev/tty",
        "(pytest) > out.log",
        "{ pytest; } > out.log 2>&1",
        "timeout 60 pytest > out.log",
        "pytest . > out.log",
    ],
)
def test_a_redirect_does_not_hide_a_whole_suite_run(line):
    assert _refused(line)


@pytest.mark.parametrize(
    "line",
    [
        "pytest tests/test_x.py > out.log 2>&1",
        "pytest > out.log tests/test_x.py",
        "pytest -n 4 tests/test_x.py 2>&1",
        'pytest -k ">" tests/test_x.py',
        "pytest --version > v.txt",
    ],
)
def test_a_named_run_with_a_redirect_is_still_allowed(line):
    assert not _refused(line)
