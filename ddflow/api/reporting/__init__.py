"""Read-only questions about the queue and the log. None of these write."""

# The operations live one module per area in this package (B-uni-splits); the public
# functions and classes are re-exported, so
# `from ddflow.api import reporting as A; A.doctor(...)` keeps working. A REBINDING is not
# shared: each function reads names from its own module, so to replace a helper or a
# constant in a test, patch the module that defines it (`reporting.health._DOCTOR_SWEEP_MAX`),
# not this package.

from __future__ import annotations

from .coordinator import coordinator_report  # noqa: F401
from .delta import delta_report  # noqa: F401
from .delta_sections import DeltaContext, DeltaPart, left_to_users  # noqa: F401
from .digest import digest_queue, waiting_line  # noqa: F401
from .health import FOLD_PROBLEMS_SHOWN, doctor, fold_problem_notes  # noqa: F401
from .hostview import resources  # noqa: F401
from .metrics_lanes import lane_wait_metrics  # noqa: F401
from .overview import STATUS_LIST_LIMIT, loops, progress, status  # noqa: F401
from .queue_changes import queue_inputs  # noqa: F401
from .records import addenda, new_reports, record_summary, show, show_many  # noqa: F401
from .recovery import plan_actions, recover  # noqa: F401
from .status_report import (  # noqa: F401
    Snapshot,
    lazy,
    main,
    periodic_report,
    snapshot,
    spawn,
    stage,
)
from .views import DEFAULT_RENDER_DIR, board, rebuild, render, replay  # noqa: F401
from .vigil import vigil_snapshot  # noqa: F401
from .waitcycles import (  # noqa: F401
    Progress,
    WaitReport,
    health_lines,
    progress_of,
    wait_alarms,
    wait_cycles,
    wait_findings,
    wait_moves,
    wait_order,
    wait_report,
    wait_rows,
)
