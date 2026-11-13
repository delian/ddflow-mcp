"""The `[verify]` section: how `ddflow verify-filed` and the no-claim lane view judge a report.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("verify")
@dataclass
class VerifyConfig:
    """Reading a report's claims back from the state (rule r-never-trust-reports)."""

    filed_needs_match: str = knob(
        "exact",
        doc="How `ddflow verify-filed` compares a record's `needs` with the expected list: `exact` (the same set; a missing OR an extra dependency is WRONG) or `superset` (the record may carry more than the manifest names, e.g. dependencies a phase adds). Either way both lists are printed.",
        choices=("exact", "superset"),
        strictest=("exact", "an extra or missing dependency is never read as a match"),
    )
    filed_max_records: int = knob(
        500,
        doc="The most records one `ddflow verify-filed` call checks; a longer manifest is refused (exit 3) rather than half-read. 0 is no cap.",
        check=int_at_least(0),
    )
    no_claim_phrases: list[str] = knob(
        factory=lambda: ["background", "still running", "waiting on", "in progress"],
        doc="Words in a stopped lane's last summary or note that make it claim work still running. Such a lane is shown as `no claim made` by `ddflow lanes` unless the live-run registry holds a live pid for its item. An empty list turns the view off.",
    )
