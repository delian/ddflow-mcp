"""Run the Hermes probes in an already started probe container and save dated fixtures.

    python probes/hermes/run_probes.py --container NAME --out tests/fixtures/harness/hermes/probes \
        --version 0.23.3 --date 2026-11-24

The container is created and removed by `runner.disposable` (see run_all.sh in the doc); this
script only drives `DockerExec`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probes as PB  # noqa: E402
import runner as R  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--date", required=True)
    a = ap.parse_args(argv)
    return run(R.DockerExec(a.container), Path(a.out), a.version, a.date)


def run(ex: R.Exec, out: Path, version: str, date: str) -> int:
    bad = 0
    for pid, _what, cmd, timeout, needs_model in PB.PROBES:
        res = ex.run(["bash", "-lc", cmd], timeout=timeout)
        R.save(out, pid, res, version=version, date=date)
        print(f"{pid}: rc={res.rc} {'NEEDS_MODEL' if needs_model else ''} {res.secs:.1f}s")
        bad += 0 if res.rc in (0, 1, 2) else 1
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
