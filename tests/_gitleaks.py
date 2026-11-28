"""The one place the tests find a gitleaks binary that RUNS (B468e07a7a9).

Candidates, in order: every `gitleaks` on PATH, `$GOBIN`/`~/go/bin`, then the pre-commit
golangenv copies (the suite points $HOME at a scratch dir, so the account's real home is read
too). If the account database lacks the uid, its username is tried; without either, only PATH
and explicit environment directories are searched. Each candidate is probed with `gitleaks
version`; a file that exists but cannot execute (a store path that was garbage collected) is
skipped, and remembered so the skip reason can name it.
"""

from __future__ import annotations

import getpass
import glob
import os
import pwd
import subprocess
from pathlib import Path

#: Seconds a candidate may take to answer `gitleaks version`.
_PROBE_S = 10


def _real_home() -> Path | None:
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        try:
            return Path(pwd.getpwnam(getpass.getuser()).pw_dir)
        except (KeyError, OSError):
            return None


def _candidates() -> list[str]:
    out: list[str] = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d:
            out.append(str(Path(d) / "gitleaks"))
    real_home = _real_home()
    home_bin = str(real_home / "go" / "bin") if real_home is not None else ""
    for d in (os.environ.get("GOBIN", ""), home_bin):
        if d:
            out.append(str(Path(d) / "gitleaks"))
    cache = os.environ.get("PRE_COMMIT_HOME")
    if cache is None and real_home is not None:
        cache = str(real_home / ".cache" / "pre-commit")
    if cache is not None:
        out += sorted(glob.glob(str(Path(cache) / "*" / "golangenv-*" / "bin" / "gitleaks")))
    return list(dict.fromkeys(p for p in out if os.path.isfile(p) and os.access(p, os.X_OK)))


def _runs(path: str) -> bool:
    try:
        return (
            subprocess.run(
                [path, "version"], capture_output=True, timeout=_PROBE_S, check=False
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def probe() -> tuple[str | None, list[str]]:
    """(the first candidate that runs or None, the candidates that exist but cannot run)."""
    broken: list[str] = []
    for path in _candidates():
        if _runs(path):
            return path, broken
        broken.append(path)
    return None, broken


def find() -> str | None:
    return probe()[0]


def skip_reason() -> str:
    found, broken = probe()
    if found:
        return ""
    if broken:
        return "gitleaks cannot run: " + ", ".join(broken) + " exist but fail `gitleaks version`"
    return "gitleaks is not installed"
