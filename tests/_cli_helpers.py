"""`run_cli`, in a module whose name cannot collide with the root ``conftest.py``.

Anything a ``multiprocessing`` *spawn* worker imports must come from here, never from
``conftest``: the worker re-imports the test module with the repo root first on
``sys.path``, where ``conftest`` is the root file, not ``tests/conftest.py``.
"""

import contextlib
import contextvars
import functools
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import _cli_server
import marked_ancestors_seam as seam
import pytest
from _wait import slow_factor

#: The quiet-machine ceiling of one CLI call; `run_cli` multiplies it by `_wait.slow_factor()`.
RUN_CLI_TIMEOUT_S = 300
#: ... capped, so a real deadlock still ends the run in half an hour.
RUN_CLI_TIMEOUT_MAX_S = 1800


def _text(blob) -> str:
    return blob.decode(errors="replace") if isinstance(blob, bytes) else (blob or "")


#: The checkout this suite is of.
CHECKOUT = Path(__file__).resolve().parents[1]


def _project(repo: Path) -> Path:
    """The absolute path of the project a command runs on. Not this checkout for a test every
    selected ci runs (`ALWAYS = True`): there it reads the project's whole event log and local
    settings, so its time and its answer follow the lanes; a help page took 43 s (B6abd7b8388)."""
    root = Path(repo).resolve()
    frame = sys._getframe(1) if root == CHECKOUT else None
    while frame is not None:
        if frame.f_globals.get("ALWAYS") is True:
            raise AssertionError(
                f"{frame.f_globals['__name__']} runs in every ci: give its command a project of its "
                "own (the `repo` fixture), not this checkout"
            )
        frame = frame.f_back
    return root


#: Whether a person's landing here needs no result of its ci and unit_tests (`[merge].require_checks`),
#: as in the test's own process (tests/conftest.py). tests/test_merge_unrun_checks.py sets it False.
LANDS_UNCHECKED = True
_LANDING = {"merge", "queue"}


def _landing_env(argv: list[str], agent: str = "") -> contextlib.AbstractContextManager:
    """The setting for a command that lands something, by a person only: an agent may not loosen it
    by a variable and is told so on stderr. A test whose agent lands calls
    `helpers.requires_no_check`."""
    from ddflow.services.identity import HARNESS_MARKERS

    marked = agent or any(os.environ.get(v) for v in ("DDFLOW_AGENT", *HARNESS_MARKERS))
    if marked or "--agent" in argv or not LANDS_UNCHECKED or not _LANDING & set(argv):
        return contextlib.nullcontext()
    return mock.patch.dict(os.environ, {"DDFLOW_MERGE_REQUIRE_CHECKS": ""})


def run_cli(repo: Path, *argv: str, agent: str = "") -> tuple[int, str, str]:
    """Invoke the CLI as a real subprocess, as an agent would: in the repository under
    test. Anchoring the cwd there keeps a launch of the tree under test the explicit
    external launch the foreign-launch guard allows (B93e00ef048), never the cross-lane
    run it refuses when the caller stands inside the checkout family. `root` is one
    absolute path, used for both `--repo` and `cwd`, so a relative arg cannot make the
    child resolve `--repo` against the cwd we just moved it into."""
    root = _project(repo)
    who = ["--agent", agent] if agent else []
    with _landing_env(list(argv), agent):
        p = _python(root, ["-m", "ddflow", "--repo", str(root), *who, *argv], " ".join(argv))
    return p.returncode, p.stdout, p.stderr


#: Runs each argv of the JSON list on stdin through the CLI's own `main`, and writes the list of
#: [exit code, stdout, stderr]. Its own stderr names each one first, so that a command which
#: blocks or ends the process is the last one named in what `_python` or `run_cli_each` raises.
_EACH = """
import contextlib, io, json, sys
from ddflow.surfaces.startup import main
got = []
for argv in json.load(sys.stdin):
    print('started:', *argv, file=sys.stderr, flush=True)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
    got.append([code, out.getvalue(), err.getvalue()])
json.dump(got, sys.stdout)
"""


def run_cli_each(repo: Path, calls: list[list[str]]) -> list[tuple[int, str, str]]:
    """`run_cli` of each of ``calls`` in turn, all in ONE process of their own: a start imports the
    whole CLI, 1.4 s of CPU, and setup that made 50 of them passed 420 s on a busy host
    (Btests-pipeline-one-process-per-gate). For setup steps; a command that IS the test runs in a
    process of its own."""
    root = _project(repo)
    argvs = [["--repo", str(root), *map(str, argv)] for argv in calls]
    said = "; ".join(" ".join(map(str, argv)) for argv in calls)
    with _landing_env([str(word) for argv in calls for word in argv]):
        p = _python(root, ["-c", _EACH], said, json.dumps(argvs))
    assert p.returncode == 0, f"{said}: exit {p.returncode}: {p.stdout}{p.stderr}"
    return [(code, out, err) for code, out, err in json.loads(p.stdout)]


def one_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build the CLI's parser once for all the in-process `cli.main` calls of this test. A real
    command builds it once per process; 168 commands in one process built the same one 168 times,
    half of what the transcripts cost. For a test that does not replace a command's handler."""
    from ddflow.surfaces import cli

    monkeypatch.setattr(cli, "build_parser", functools.cache(cli.build_parser))


@functools.cache
def _shared_parser() -> Any:
    from ddflow.surfaces import cli

    return cli.build_parser()


def run_cli_here(repo: Path, *argv: str, agent: str = "") -> tuple[int, str, str]:
    """`run_cli` without a process of its own: the same words through the CLI's `main`, standing in
    ``repo``, with an empty stdin and nobody named yet, as a new process starts. A start costs 1.4 s
    of CPU, this a tenth of it. For a test of what a command does; one about the process itself
    (its streams, its exit, what it imports) or that replaces a handler keeps `run_cli`."""
    from ddflow.surfaces import cli

    root, parser = _project(repo), _shared_parser()
    words = ["--repo", str(root), *(["--agent", agent] if agent else []), *map(str, argv)]
    out, err = io.StringIO(), io.StringIO()
    with (
        mock.patch.object(cli, "build_parser", lambda: parser),
        mock.patch.object(cli, "_NOTICES", type(cli._NOTICES)()),
        mock.patch.object(cli, "_guard_foreign_launch", lambda: cli.OK),
        mock.patch.object(sys, "stdin", io.StringIO("")),
        mock.patch.dict(os.environ),  # what the command sets ends with it
        contextlib.chdir(root),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        try:
            code = contextvars.Context().run(cli.main, words)
        except SystemExit as exc:  # argparse's own usage errors, as the interpreter takes them
            code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
            if isinstance(exc.code, str):
                err.write(exc.code + "\n")
    return int(code or 0), out.getvalue(), err.getvalue()


def run_setup(repo: Path, *calls: list[str]) -> None:
    """`run_cli_each` of the steps a test only builds on, each of which must succeed."""
    for argv, (code, out, err) in zip(calls, run_cli_each(repo, list(calls)), strict=True):
        assert code == 0, f"ddflow {' '.join(argv)}: exit {code}: {out}{err}"


def count_starts(monkeypatch) -> list[str]:
    """What each ddflow process `run_cli` and `run_cli_each` start from now on is for, one entry
    a process: its length is a budget no host load changes, which a wall clock is not."""
    said: list[str] = []
    real = _python

    def counted(root: Path, args: list[str], what: str, stdin: str | None = None):
        said.append(what)
        return real(root, args, what, stdin)

    monkeypatch.setattr(sys.modules[__name__], "_python", counted)
    return said


def _python(root: Path, args: list[str], said: str, stdin: str | None = None):
    """One Python child standing in ``root`` with the tree under test on its path."""
    path = seam.pythonpath(str(Path(__file__).resolve().parents[1]))
    return _spawn(root, {**os.environ, "PYTHONPATH": path}, args, said, stdin)


def run_ddflow(
    cwd: Path, env: dict[str, str], argv: list[str], stdin: str | None = None
) -> subprocess.CompletedProcess:
    """``python -m ddflow`` of ``argv`` in ``cwd`` with exactly ``env``: for a file with a spawn
    helper of its own. `run_cli`'s ceiling, and its fork server when that is on."""
    words = [str(word) for word in argv]
    return _spawn(cwd, env, ["-m", "ddflow", *words], " ".join(words), stdin)


def _spawn(cwd: Path, env: dict[str, str], args: list[str], said: str, stdin: str | None):
    """The one place a ddflow child is started: through the fork server when it is on
    (`_cli_server`), else, and wherever a fork would not be the same, as a process."""
    more = {} if stdin is None else {"input": stdin}
    # The ceiling for a hang, not a measurement: a CLI start under the load of many agents'
    # ci runs takes minutes (Bfaef48ced6), so it grows with the load (tests/_wait.py).
    limit = min(RUN_CLI_TIMEOUT_S * slow_factor(), RUN_CLI_TIMEOUT_MAX_S)
    try:
        if _cli_server.enabled():
            done = _cli_server.try_run(
                args,
                cwd=str(cwd),
                env=env,
                pythonpath=seam.pythonpath(str(Path(__file__).resolve().parents[1])),
                stdin=stdin,
                timeout=limit,
            )
            if done is not None:
                return done
        return subprocess.run(
            [sys.executable, *args], capture_output=True, text=True, env=env, cwd=str(cwd),
            timeout=limit, **more,
        )  # fmt: skip
    except subprocess.TimeoutExpired as exc:  # say WHICH command, with what it printed
        seen = f"stdout={_text(exc.stdout)!r} stderr={_text(exc.stderr)!r}"
        raise AssertionError(f"`ddflow {said}` did not finish within {limit:.0f}s: {seen}") from exc


def person_sets(repo, section: str, line: str):
    """A guarded setting as a person writes it, in the machine-local file: an agent's `ddflow
    config` and its environment may not change one (`approvals.env_guard`). Merged into what the
    file already holds. Returns a call that puts the file back as it was."""
    from ddflow.adapters import toml as TOML

    local = Path(repo) / ".ddflow" / "local" / "config.toml"
    before = local.read_text() if local.exists() else None
    doc = TOML.DEFAULT.loads(before or "")
    doc.setdefault(section, {}).update(TOML.DEFAULT.loads(line))
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(TOML.DEFAULT.dumps(doc))

    def undo() -> None:
        if before is None:
            local.unlink()
        else:
            local.write_text(before)

    return undo
