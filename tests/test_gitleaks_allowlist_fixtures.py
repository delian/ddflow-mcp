"""Bug B48ebcef8cc: the wake-sinks redaction fixture is allowlisted by VALUE, never by path.

`tests/test_wake_sinks.py::test_the_payload_is_bounded_and_free_of_secrets` holds a fake
`sk-` secret to prove the wake payload is redacted; gitleaks' generic-api-key rule read it as
a key in the two commits that introduced it, and the pre-push hook refused every push.
History cannot be rewritten, so `.gitleaks.toml` names the filler value. These checks pin
that the entry is a named value (not a `tests/` path exclusion) and, when a gitleaks binary
is available, that a different key-shaped value in a test file still fires.

The values are built from pieces so the repository's own scan does not read them here.
"""

from __future__ import annotations

import glob
import os
import pwd
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_FILLER = "sk-" + "abcdef" + "0123456789" + "abcdef" + "0123456789"  # sequential: not real
_OTHER_KEY = "sk-" + "Zq8Lw3Rt7Yp2Vn5Xc9Bm4Hd6Jf1Ka0Ge"  # a realistic, non-sequential key
_CFG = tomllib.loads((ROOT / ".gitleaks.toml").read_text("utf-8"))


def _gitleaks() -> str | None:
    found = shutil.which("gitleaks")
    if found:
        return found
    # the suite points $HOME at a scratch dir, so the pre-commit cache is read from the
    # account's real home too
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    cache = Path(os.environ.get("PRE_COMMIT_HOME", real_home / ".cache" / "pre-commit"))
    hits = sorted(glob.glob(str(cache / "*" / "golangenv-*" / "bin" / "gitleaks")))
    return hits[0] if hits else None


def test_the_filler_value_is_allowlisted_by_name():
    named = [
        rx
        for a in _CFG["allowlists"]
        if not a.get("paths") and "targetRules" not in a
        for rx in a.get("regexes", [])
        if re.search(rx, f'secret = "{_FILLER}"')
    ]
    assert named, "no value allowlist excuses the wake-sinks filler secret"
    # each such regex is that one value, not a shape: a different key must not match it
    for rx in named:
        assert not re.search(rx, f'secret = "{_OTHER_KEY}"'), rx
        assert not re.search(rx, "sk-" + "abcdef" + "0123456789" + "abcdef" + "012345678X"), rx


def test_no_allowlist_excludes_the_tests_directory():
    for a in _CFG["allowlists"]:
        for p in a.get("paths", []):
            assert not re.search(p, "tests/test_wake_sinks.py"), (
                f"a path allowlist covers tests/: a real key pasted into a test would pass: {p}"
            )
    assert not _CFG.get("allowlist", {}).get("paths"), "the legacy global path allowlist is set"


def _scan(tmp_path: Path, text: str) -> int:
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_x.py").write_text(text, "utf-8")
    run = subprocess.run(
        [
            _gitleaks() or "",
            "dir",
            "--no-banner",
            "--config",
            str(ROOT / ".gitleaks.toml"),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode in (0, 1), run.stderr
    return run.returncode


needs_gitleaks = pytest.mark.skipif(_gitleaks() is None, reason="gitleaks is not installed")


@needs_gitleaks
def test_the_filler_scans_clean_and_another_key_in_a_test_file_still_fires(tmp_path):
    line = '    secret = "{}"  # matches [session].redact_patterns\n'
    assert _scan(tmp_path, line.format(_FILLER)) == 0
    assert _scan(tmp_path, line.format(_OTHER_KEY)) == 1
