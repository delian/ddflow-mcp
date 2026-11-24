"""Run the model-call probes (HR-probes-model) in the started probe container, save dated fixtures.

GEMINI_API_KEY is read from the CALLER'S environment (never printed) and passed to the container
by NAME only. python probes/hermes/run_model_probes.py --container NAME --out DIR --version 0.23.3 --date 2026-11-24
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_probes as MP
import runner as R

#: Hermes retries a 429 inside itself (10 minutes a time), so the run may show nothing but a timeout:
#: its own log is the proof, and any line of it ends the batch.
QUOTA_CHECK = (
    "grep -rhoE 'HTTP 429|RESOURCE_EXHAUSTED' /probe --include=agent.log 2>/dev/null | head -1"
)


def run(
    ex: R.Exec,
    out: Path,
    version: str,
    date: str,
    secrets,
    budget_s: float = 1800.0,
    batch_budget_s: float = 2700.0,
    clock=time.monotonic,
) -> int:
    """Run the batch in order; STOP at the first rate limit (the run's own output or Hermes's log) and
    return 1: never the next prompt, another key or another provider. The 45 minute batch budget is
    checked before each prompt (a spent budget returns 3), and one prompt's retry budget is cut to
    what is left of it; a single run is bounded by its own wall time (``WALL_S``)."""
    t0 = clock()
    for p in MP.PROBES:
        if clock() - t0 > batch_budget_s:
            print("batch budget spent, stopping")
            return 3
        left = max(0.0, batch_budget_s - (clock() - t0))
        res = R.backoff_run(
            ex, ["bash", "-lc", p.cmd], timeout=p.timeout, budget_s=min(budget_s, left)
        )
        R.save(out, p.id, res, version=version, date=date, secrets=secrets)
        limited = R.rate_limited(res) or bool(
            ex.run(["bash", "-lc", QUOTA_CHECK], timeout=30).stdout.strip()
        )
        print(f"{p.id}: rc={res.rc} {res.secs:.1f}s{' RATE-LIMITED, stopping' if limited else ''}")
        if limited:
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--budget-s", type=float, default=1800.0)
    a = ap.parse_args(argv)
    if "lan-host.invalid" in MP.LAN_URL:
        sys.stderr.write("set DDFLOW_PROBE_LAN_URL to the endpoint (it is never committed)\n")
        return 2
    value = os.environ.get(MP.KEY_ENV, "") if MP.KEY_ENV else ""
    if MP.KEY_ENV and not value:
        sys.stderr.write(f"{MP.KEY_ENV} is not set in the environment\n")
        return 2
    ex = R.DockerExec(a.container, env_names=(MP.KEY_ENV,) if MP.KEY_ENV else ())
    host = (
        MP.LAN_URL.split("//", 1)[-1].split(":", 1)[0].split("/", 1)[0]
    )  # redacted from every fixture
    return run(ex, Path(a.out), a.version, a.date, tuple(x for x in (value, host) if x), a.budget_s)


if __name__ == "__main__":
    sys.exit(main())
