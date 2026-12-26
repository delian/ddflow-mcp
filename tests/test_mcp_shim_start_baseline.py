"""B2eea6e73b5: what the shim takes for its own code is what it imported, not what is there later."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = """
import sys
from ddflow.mcpshim import shim as SH, stale as ST

class Seen(SH.Shim):
    def run(self, *_streams):
        now = ST.own_scan(self.src_root)
        print("changed" if ST.stamp(self.own) != ST.stamp(now) else "the same")
        return 0

SH.Shim = Seen
sys.exit(SH.main(["--repo", sys.argv[1]]))
"""

#: As a merge would do in that very moment: a module rewrites another one while it is imported.
LATE = """
from pathlib import Path as _P
_F = _P(__file__).with_name("notice.py")
_F.write_text(_F.read_text() + "\\nLATE = 1\\n")
"""


def _starts(tmp_path: Path, extra: str) -> str:
    pkg = tmp_path / "pkg" / "ddflow"
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "ddflow" / "mcpshim", pkg / "mcpshim", ignore=skip)
    shutil.copy(ROOT / "ddflow" / "__init__.py", pkg)
    path = pkg / "mcpshim" / "snapshot.py"
    path.write_text(path.read_text() + extra)
    repo = tmp_path / "proj"
    (repo / ".ddflow").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("DDFLOW")}
    r = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(repo)],
        env={**env, "PYTHONPATH": str(tmp_path / "pkg")},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_a_shim_whose_code_changes_while_it_starts_notices(tmp_path):
    assert _starts(tmp_path, LATE) == "changed", "it runs the old code and never notices"


def test_an_undisturbed_start_sees_its_own_code(tmp_path):
    assert _starts(tmp_path, "") == "the same"
