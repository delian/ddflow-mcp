"""What the unit_tests gate runs for one item, and why: the answer `testscope` gives (split out of
it, r-small-files)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .testselect import Selected


@dataclass
class Scope:
    """What the unit_tests gate runs for one item, and why: the whole suite, or only the
    tests the change reaches. ``command`` is the command to run ("" = the gate's own)."""

    scope: str  #: "selected" | "full"
    why: str
    command: str = ""
    tests: list[Selected] = field(default_factory=list)
    changed_lines: int | None = None
    cut: list[Selected] = field(default_factory=list)  #: over `max_files`, not run
    cut_at: list[str] = field(default_factory=list)  #: hubs the import walk did not pass
    max_files: int = 0
    #: "covered by ci ...": the item's ci gate already ran every test this gate would, on
    #: this very tree, so there is nothing to run (scope is then "covered").
    covered_by: str = ""
    #: The whole suite is what this would run only because the item's ci gate has not passed
    #: on this tree: the gate refuses and says to rerun ci (B9de2a7dc3e).
    needs_ci: bool = False
    #: Why the covering ci run is partial (red only where the base is): the gate it covers is, too.
    red: str = ""
    #: extra evidence keys of a covered scope (the run that covered it)
    via: dict[str, object] = field(default_factory=dict)
    #: The tests here stand in for a whole suite nobody asked for: a pass is PARTIAL, the whole
    #: suite is left to the scheduled run (`deferred_outcome.settle_unit_tests`).
    deferred: bool = False

    def evidence(self) -> dict[str, object]:
        ev: dict[str, object] = {"scope": self.scope, "scope_why": self.why}
        if self.changed_lines is not None:
            ev["changed_lines"] = self.changed_lines
        if self.covered_by:
            ev["covered_by"] = self.covered_by
        ev.update(self.via)
        if self.scope == "selected":
            ev["selected_tests"] = [{"path": t.path, "reason": t.reason} for t in self.tests]
            ev["max_files"] = self.max_files
            ev["cut_tests"] = [{"path": t.path, "reason": t.reason} for t in self.cut]
            ev["cut_at_hubs"] = self.cut_at
        return ev
