"""The tests' gitleaks lookup runs each candidate before it trusts it (B468e07a7a9).

`$HOME/go/bin/gitleaks` existed but was linked against a nix store path that had been garbage
collected, so executing it died with ENOENT naming the binary: 20 gitleaks tests failed and the
pre-push hook refused the push, while the pre-commit copy ran fine. `shutil.which` found the broken
one first. The shared helper probes every candidate with `gitleaks version`, takes the first that
runs and, when none does, says which were broken.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import _gitleaks
from _gitleaks import find, skip_reason


def _fake(dir_: Path, body: str) -> Path:
    dir_.mkdir(parents=True, exist_ok=True)
    exe = dir_ / "gitleaks"
    exe.write_text(body, "utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


BROKEN = "#!/nonexistent/interpreter\n"
WORKING = "#!/bin/sh\necho 8.0.0\n"


def _env(monkeypatch, tmp_path: Path, *dirs: Path) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(str(d) for d in dirs))
    monkeypatch.setenv("PRE_COMMIT_HOME", str(tmp_path / "no-cache"))
    monkeypatch.delenv("GOBIN", raising=False)
    monkeypatch.setattr(_gitleaks, "_real_home", lambda: tmp_path / "home")


def _missing_passwd_entry(monkeypatch) -> None:
    def missing(account: object) -> None:
        raise KeyError(account)

    monkeypatch.setattr(_gitleaks.pwd, "getpwuid", missing)
    monkeypatch.setattr(_gitleaks.pwd, "getpwnam", missing)


def test_missing_uid_uses_username_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    good = _fake(home / "go" / "bin", WORKING)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("PRE_COMMIT_HOME", str(tmp_path / "no-cache"))
    monkeypatch.delenv("GOBIN", raising=False)
    _missing_passwd_entry(monkeypatch)
    monkeypatch.setattr(_gitleaks.getpass, "getuser", lambda: "account")
    monkeypatch.setattr(
        _gitleaks.pwd,
        "getpwnam",
        lambda name: SimpleNamespace(pw_dir=str(home)),
    )
    assert find() == str(good)


def test_missing_passwd_entry_still_uses_path(monkeypatch, tmp_path):
    good = _fake(tmp_path / "path", WORKING)
    monkeypatch.setenv("PATH", str(good.parent))
    monkeypatch.setenv("PRE_COMMIT_HOME", str(tmp_path / "no-cache"))
    monkeypatch.delenv("GOBIN", raising=False)
    _missing_passwd_entry(monkeypatch)
    assert find() == str(good)


def test_missing_passwd_entry_without_candidates_skips_cleanly(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("PRE_COMMIT_HOME", str(tmp_path / "no-cache"))
    monkeypatch.delenv("GOBIN", raising=False)
    _missing_passwd_entry(monkeypatch)
    assert find() is None
    assert "not installed" in skip_reason()


def test_a_broken_candidate_first_on_path_is_passed_over(monkeypatch, tmp_path):
    bad = _fake(tmp_path / "a", BROKEN)
    good = _fake(tmp_path / "b", WORKING)
    _env(monkeypatch, tmp_path, bad.parent, good.parent)
    assert find() == str(good)


def test_with_only_a_broken_candidate_the_skip_names_it(monkeypatch, tmp_path):
    bad = _fake(tmp_path / "a", BROKEN)
    _env(monkeypatch, tmp_path, bad.parent)
    assert find() is None
    reason = skip_reason()
    assert str(bad) in reason and "cannot run" in reason, reason


def test_with_no_candidate_the_skip_says_not_installed(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, tmp_path / "empty")
    assert find() is None
    assert "not installed" in skip_reason()
