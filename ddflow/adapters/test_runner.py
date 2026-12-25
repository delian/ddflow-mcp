"""The `TestRunner` port: how ddflow reads and narrows the project's own test command.

The project's configured ci / unit_tests command stays the source of truth (what runs, in which
launcher, with which options). A runner only DESCRIBES it for ddflow: whether a command is its
kind, how to narrow it to named test ids, whether and how it stops at the first failure and how
to lift that, which failures an output names, how to list ids. pytest is one adapter
(`ddflow.services.testrunner.pytest_runner`); Go, Cargo, Jest/Vitest, CTest and anything declared
in `[test_runner]` are others, so C++, Rust, Go, JavaScript and mixed-stack projects use the same
promiscuous proof, member bisect and deferred whole-suite run as a Python one.

Every method is pure text in, text out: nothing here starts a process. A runner that cannot do a
thing says so (`""`, `None`, `False`) and the caller records the proof PARTIAL or UNAVAILABLE,
never a pass. Stdlib only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .ports import port

#: `unpassed`'s answer where the run says nothing test by test: no evidence, never a pass.
NO_RESULTS = "no per-test results"


@dataclass(frozen=True)
class Caps:
    """What a runner can do; a consumer degrades (partial / unavailable) where it cannot."""

    can_narrow_by_id: bool = False
    can_list_ids: bool = False
    can_lift_fail_fast: bool = False
    reports_per_test: bool = False


@port
class TestRunner(Protocol):
    """One test-runner kind. Home: `ddflow.adapters.test_runner`; adapters in
    `ddflow.services.testrunner`; fake `FakeTestRunner`."""

    name: str
    caps: Caps

    def recognizes(self, command: str) -> bool:
        """Whether ``command`` itself runs this kind of runner."""

    def narrow(self, command: str, ids: Sequence[str], root: Path) -> str:
        """``command`` narrowed to run only ``ids``, "" when it cannot be."""

    def stops_early(self, command: str) -> bool:
        """Whether ``command`` may stop at its first failure (unreadable: True)."""

    def stops_explicitly(self, command: str) -> bool:
        """Whether ``command`` ASKS to stop at the first failure (a `-x`, a `--bail`), as against
        a runner that merely does so by default: a lift undoes the default, never the ask."""

    def appendable(self, command: str) -> bool:
        """Whether an argument appended at the end of ``command`` reaches its runner."""

    def lift_fail_fast(
        self, command: str, env: Mapping[str, str]
    ) -> tuple[str, dict[str, str]] | None:
        """``(command, env)`` that cannot stop at the first failure; None when it cannot be."""

    def hides_paths(self, command: str, env: Mapping[str, str], root: Path) -> bool:
        """Whether the command or the project's runner config leaves tests out of the run."""

    def counts(self, text: str) -> dict[str, int]:
        """``{"passed": n, "failed": n, ...}`` the output's own summary reports ({} when none)."""

    def tests_failed(self, evidence: Mapping[str, object]) -> bool:
        """Whether a failed run's evidence says tests ran and some failed (not a usage error)."""

    def failures(self, text: str) -> list[dict[str, str]]:
        """``[{"id", "why", "kind"}]`` for each failing test the output names."""

    def report_env(self, env: Mapping[str, str], path: Path) -> dict[str, str]:
        """What to add to ``env`` so the run also writes its per-test results to ``path``; {}
        when the runner's own output is all there is."""

    def unpassed(self, text: str, report: str, ids: Sequence[str]) -> dict[str, str]:
        """Why each of ``ids`` did NOT pass in a finished run, by its output ``text`` and the
        ``report`` it wrote: 'failed' (the id, or another test of its file), 'skipped', 'not
        run', or `NO_RESULTS`. {} only when the run shows every one of them passed."""

    def ran_nothing(self, text: str) -> bool:
        """Whether a run that exited 0 and reports per-test counts ran no test at all (a narrowed
        run whose ids matched nothing is not a pass)."""

    def unfiltered(self, command: str) -> str:
        """``command`` with the project's own selection filters (markers, keywords) off, so a test
        named explicitly is not deselected by them."""

    def probe_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        """The narrowed command for a member probe: nothing deselected, rooted at ``root``."""

    def collect_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        """A command that LISTS the ids a narrowed run would run, "" when it cannot."""

    def listed_ids(self, output: str) -> set[str]:
        """The ids a listing command printed."""

    def file_of(self, test_id: str) -> str:
        """The file (or other coarse unit) ``test_id`` lives in, to narrow a listing to."""

    def needs_listing(self, test_id: str) -> bool:
        """Whether only the runner's own listing can say the id exists in a tree (a parametrised
        case), not a text search of its file."""

    def listing_is_exhaustive(self) -> bool:
        """Whether a finished listing that names none of the ids asked proves them absent (else an
        empty listing says nothing)."""

    def locate(self, root: Path, test_id: str) -> str:
        """What to hand the runner for ``test_id`` in ``root``: "" when the test's file is not
        there, a coarser id when only the test is missing, else the id."""

    def names(self, failed: str, wanted: str) -> bool:
        """Whether the failing id ``failed`` is (part of) the ``wanted`` one."""

    def loosen(self, asked: Sequence[str]) -> list[str]:
        """Coarser ids to retry with when the runner found none of ``asked`` (else the same)."""

    def not_found(self, evidence: Mapping[str, object]) -> bool:
        """Whether a failed run's evidence says the runner did not find an id asked for."""
