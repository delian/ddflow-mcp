"""The `ddflow` argument parser, one module per command group.

`cli.build_parser` builds the root parser and its global options, then calls each module's
`register(s)` in the order of `REGISTER_ORDER` -- which is the order `ddflow --help` lists
the subcommands, so it is part of the interface.
"""

from __future__ import annotations

from . import (
    agent_settings,
    approvals,
    by_convention,
    chore,
    completion,
    decide,
    docs,
    flow,
    grants,
    health,
    jobs,
    knowledge,
    lanes,
    lifecycle,
    maintenance,
    metrics,
    plan,
    queue,
    recordkinds,
    records,
    report,
    reporting,
    review,
    rules,
    schedule,
    workflow,
)

#: Each command group's `register`, in `ddflow --help` order.
REGISTER_ORDER = (
    queue.register,
    chore.register,
    agent_settings.register,
    grants.register,
    approvals.register,
    plan.register,
    lifecycle.register,
    flow.register,
    jobs.register,
    schedule.register,
    knowledge.register,
    rules.register,
    records.register,
    recordkinds.register,
    reporting.register,
    report.register,
    maintenance.register,
    lanes.register,
    health.register,
    decide.register,
    completion.register,
    docs.register,
    metrics.register,
    review.register,
    workflow.register,
    by_convention.register,
)
