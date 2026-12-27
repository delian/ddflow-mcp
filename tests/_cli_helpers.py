"""`run_cli`, in a module whose name cannot collide with the root ``conftest.py``.

Anything a ``multiprocessing`` *spawn* worker imports must come from here, never from
``conftest``: the worker re-imports the test module with the repo root first on
``sys.path``, where ``conftest`` is the root file, not ``tests/conftest.py``.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import marked_ancestors_seam as seam
from _wait import slow_factor

#: The quiet-machine ceiling of one CLI call; `run_cli` multiplies it by `_wait.slow_factor()`.
RUN_CLI_TIMEOUT_S = 300
#: ... capped, so a real deadlock still ends the run in half an hour.
RUN_CLI_TIMEOUT_MAX_S = 1800


def _text(blob) -> str:
    return blob.decode(errors="replace") if isinstance(blob, bytes) else (blob or "")


def run_cli(repo: Path, *argv: str, agent: str = "") -> tuple[int, str, str]:
    """Invoke the CLI as a real subprocess, as an agent would: in the repository under
    test. Anchoring the cwd there keeps a launch of the tree under test the explicit
    external launch the foreign-launch guard allows (B93e00ef048), never the cross-lane
    run it refuses when the caller stands inside the checkout family. `root` is one
    absolute path, used for both `--repo` and `cwd`, so a relative arg cannot make the
    child resolve `--repo` against the cwd we just moved it into."""
    root = Path(repo).resolve()
    who = ["--agent", agent] if agent else []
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
    root = Path(repo).resolve()
    argvs = [["--repo", str(root), *map(str, argv)] for argv in calls]
    said = "; ".join(" ".join(map(str, argv)) for argv in calls)
    p = _python(root, ["-c", _EACH], said, json.dumps(argvs))
    assert p.returncode == 0, f"{said}: exit {p.returncode}: {p.stdout}{p.stderr}"
    return [(code, out, err) for code, out, err in json.loads(p.stdout)]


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
    env = {**os.environ, "PYTHONPATH": seam.pythonpath(str(Path(__file__).resolve().parents[1]))}
    more = {} if stdin is None else {"input": stdin}
    # The ceiling for a hang, not a measurement: a CLI start under the load of many agents'
    # ci runs takes minutes (Bfaef48ced6), so it grows with the load (tests/_wait.py).
    limit = min(RUN_CLI_TIMEOUT_S * slow_factor(), RUN_CLI_TIMEOUT_MAX_S)
    try:
        return subprocess.run(
            [sys.executable, *args], capture_output=True, text=True, env=env, cwd=str(root),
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
