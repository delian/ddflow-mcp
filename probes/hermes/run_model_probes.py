"""Run the model-call probes (HR-probes-model) in the started probe container, save dated fixtures.

GEMINI_API_KEY is read from the CALLER'S environment (never printed) and passed to the container
by NAME only. python probes/hermes/run_model_probes.py --container NAME --out DIR --version 0.23.3 --date 2026-11-24
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_probes as MP
import runner as R


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--budget-s", type=float, default=1800.0)
    a = ap.parse_args(argv)
    value = os.environ.get(MP.KEY_ENV, "")
    if not value:
        sys.stderr.write(f"{MP.KEY_ENV} is not set in the environment\n")
        return 2
    ex = R.DockerExec(a.container, env_names=(MP.KEY_ENV,))
    bad = 0
    for p in MP.PROBES:
        res = R.backoff_run(ex, ["bash", "-lc", p.cmd], timeout=p.timeout, budget_s=a.budget_s)
        R.save(Path(a.out), p.id, res, version=a.version, date=a.date, secrets=(value,))
        print(
            f"{p.id}: rc={res.rc} {res.secs:.1f}s{' RATE-LIMITED' if R.rate_limited(res) else ''}"
        )
        bad += 1 if R.rate_limited(res) else 0
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
