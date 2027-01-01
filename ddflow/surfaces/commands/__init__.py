"""Command families, split out of `cli.py`, and the table of their handlers.

Each module owns one family and imports the shared kernel from `..context` -- never
from `..cli`, which would recreate the module-level cycle `test_layering` forbids.

A parser takes its handlers from HERE (``from ..commands import cmd_wait``) and gets a function that
finds the real one when it is called: the parser is built on every start, and importing every handler
for it imported the whole api, `--help` included (B31990d1aa8). Before the first handler runs,
`light_start.full()` has loaded all of the api, so what its modules register is there for every command
that acts.
"""

# the imports under TYPE_CHECKING are read by tools, never by this module
# ruff: noqa: F401

from __future__ import annotations

from collections.abc import Callable
from functools import cache
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ...core import light_start

if TYPE_CHECKING:  # what the test selector and a type checker read; `HANDLER_OF` is what runs
    from ..cli import cmd_mcp
    from ..cli_commands import cmd_approve, cmd_item_update, cmd_loops, cmd_progress
    from .approvals import (
        cmd_approvals_answer,
        cmd_approvals_approve,
        cmd_approvals_ask,
        cmd_approvals_attest,
        cmd_approvals_deny,
        cmd_approvals_list,
        cmd_approvals_log,
        cmd_approvals_pending,
        cmd_approvals_question,
        cmd_approvals_relay,
        cmd_approvals_request,
        cmd_approvals_revoke,
        cmd_approvals_settle,
        cmd_approvals_show,
        cmd_approvals_why,
        cmd_approvals_withdraw,
    )
    from .chore import cmd_chore_approve, cmd_chore_commit
    from .ci import cmd_ci
    from .decisions import cmd_decision
    from .export import cmd_export
    from .grants import cmd_grant_add, cmd_grant_list
    from .harness import (
        cmd_harness,
        cmd_harness_record,
        cmd_model,
        cmd_model_list,
        cmd_model_resolve,
    )
    from .knowledge import (
        cmd_bug,
        cmd_history,
        cmd_job,
        cmd_lesson,
        cmd_memory,
        cmd_recall,
        cmd_research,
        cmd_session,
    )
    from .lanes import cmd_lanes
    from .lifecycle import cmd_wait
    from .onboard import cmd_onboard
    from .operations import (
        cmd_cadence,
        cmd_cleanup,
        cmd_external,
        cmd_import,
        cmd_pins,
        cmd_precommit,
    )
    from .queue import cmd_phase_add, cmd_task_add
    from .reporting import (
        cmd_board,
        cmd_bug_show,
        cmd_doctor,
        cmd_render,
        cmd_replay,
        cmd_research_show,
        cmd_show,
        cmd_status,
        render_rebuild,
        render_recover,
    )
    from .review import cmd_review, cmd_reviewers
    from .schedule import cmd_schedule
    from .setup import (
        cmd_adopt,
        cmd_companions,
        cmd_config,
        cmd_help,
        cmd_hooks,
        cmd_init,
        cmd_prompts,
        cmd_upgrade,
    )
    from .verify import cmd_verify
    from .workflow import cmd_workflow

#: Handler -> the module that defines it, relative to this package. The imports above, as data
#: (`tests/test_import_budget.py` holds the two together).
HANDLER_OF = {
    # ..cli
    "cmd_mcp": "..cli",
    # ..cli_commands
    "cmd_approve": "..cli_commands",
    "cmd_item_update": "..cli_commands",
    "cmd_loops": "..cli_commands",
    "cmd_progress": "..cli_commands",
    # .approvals
    "cmd_approvals_answer": ".approvals",
    "cmd_approvals_approve": ".approvals",
    "cmd_approvals_ask": ".approvals",
    "cmd_approvals_attest": ".approvals",
    "cmd_approvals_deny": ".approvals",
    "cmd_approvals_list": ".approvals",
    "cmd_approvals_log": ".approvals",
    "cmd_approvals_pending": ".approvals",
    "cmd_approvals_question": ".approvals",
    "cmd_approvals_relay": ".approvals",
    "cmd_approvals_request": ".approvals",
    "cmd_approvals_revoke": ".approvals",
    "cmd_approvals_settle": ".approvals",
    "cmd_approvals_show": ".approvals",
    "cmd_approvals_why": ".approvals",
    "cmd_approvals_withdraw": ".approvals",
    # .chore
    "cmd_chore_approve": ".chore",
    "cmd_chore_commit": ".chore",
    # .ci
    "cmd_ci": ".ci",
    # .decisions
    "cmd_decision": ".decisions",
    # .export
    "cmd_export": ".export",
    # .grants
    "cmd_grant_add": ".grants",
    "cmd_grant_list": ".grants",
    # .harness
    "cmd_harness": ".harness",
    "cmd_harness_record": ".harness",
    "cmd_model": ".harness",
    "cmd_model_list": ".harness",
    "cmd_model_resolve": ".harness",
    # .knowledge
    "cmd_bug": ".knowledge",
    "cmd_history": ".knowledge",
    "cmd_job": ".knowledge",
    "cmd_lesson": ".knowledge",
    "cmd_memory": ".knowledge",
    "cmd_recall": ".knowledge",
    "cmd_research": ".knowledge",
    "cmd_session": ".knowledge",
    # .lanes
    "cmd_lanes": ".lanes",
    # .lifecycle
    "cmd_wait": ".lifecycle",
    # .onboard
    "cmd_onboard": ".onboard",
    # .operations
    "cmd_cadence": ".operations",
    "cmd_cleanup": ".operations",
    "cmd_external": ".operations",
    "cmd_import": ".operations",
    "cmd_pins": ".operations",
    "cmd_precommit": ".operations",
    # .queue
    "cmd_phase_add": ".queue",
    "cmd_task_add": ".queue",
    # .reporting
    "cmd_board": ".reporting",
    "cmd_bug_show": ".reporting",
    "cmd_doctor": ".reporting",
    "cmd_render": ".reporting",
    "cmd_replay": ".reporting",
    "cmd_research_show": ".reporting",
    "cmd_show": ".reporting",
    "cmd_status": ".reporting",
    "render_rebuild": ".reporting",
    "render_recover": ".reporting",
    # .review
    "cmd_review": ".review",
    "cmd_reviewers": ".review",
    # .schedule
    "cmd_schedule": ".schedule",
    # .setup
    "cmd_adopt": ".setup",
    "cmd_companions": ".setup",
    "cmd_config": ".setup",
    "cmd_help": ".setup",
    "cmd_hooks": ".setup",
    "cmd_init": ".setup",
    "cmd_prompts": ".setup",
    "cmd_upgrade": ".setup",
    # .verify
    "cmd_verify": ".verify",
    # .workflow
    "cmd_workflow": ".workflow",
}


@cache
def _bound_late(name: str) -> Callable[..., Any]:
    """The function a parser binds for ``name``: it looks the handler up at each call."""

    def handler(*args: Any, **kwargs: Any) -> Any:
        light_start.full()
        return getattr(import_module(HANDLER_OF[name], __name__), name)(*args, **kwargs)

    handler.__name__ = handler.__qualname__ = name
    return handler


def __getattr__(name: str) -> Callable[..., Any]:
    if name not in HANDLER_OF:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return _bound_late(name)
