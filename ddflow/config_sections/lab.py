"""The `[lab]` section: the cross-agent pair lab (XA-pair-fakes).

A new file here is a new section, nothing more registers. The fake lab
(tests/fixtures/xagent) reads `fixture_max_age_months` to flag a worker-stream fixture that is
old enough to re-record. Set four ways: config file, `ddflow config`, MCP, org lock."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("lab")
@dataclass
class LabConfig:
    """The pair lab: recorded worker streams and the delegation contract asserted against them."""

    fixture_max_age_months: int = knob(
        6,
        doc="A worker-stream fixture of the pair lab (tests/fixtures/xagent/<family>) older than this many whole months is flagged for re-recording, next to the ones written from documentation and never recorded. A flag, never a failure: the lab still runs on it.",
        check=int_at_least(1),
    )
