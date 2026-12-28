"""Words the command line offers as choices and the api acts on: one list for both.

The parser is built on every start, `--help` included, so it takes them from here and not from the api
modules that act on them (B31990d1aa8).
"""

from __future__ import annotations

#: The stages of `ddflow onboard` (`api.onboard`).
ONBOARD_STAGES = ("status", "preflight", "legacy", "memory", "test-gate", "verify", "harness")

#: `schedule preview <form>`: the form that is a condition over facts, not a time (`api.schedule`).
WHEN_FORM = "when"

#: What a bug's severity may be, mildest first (`api.knowledge.bug_list`).
BUG_SEVERITIES = ("low", "medium", "high", "critical")
