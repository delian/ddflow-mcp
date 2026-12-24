"""`FakeTestRunner`: a scripted `TestRunner` for tests of the proof, the probe and the baseline.

It recognises commands starting with ``fake-test`` and narrows to ``fake-test --only <ids>``;
failures are the ``FAILED <id>`` lines of an output, summed by ``N passed`` lines. Nothing is run.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from ..test_runner import Caps, TestRunner
from . import fake

_USAGE = 4


@fake
class FakeTestRunner(TestRunner):
    """The smallest runner every consumer of the port can be driven by."""

    name = "fake"
    caps = Caps(
        can_narrow_by_id=True, can_list_ids=True, can_lift_fail_fast=True, reports_per_test=True
    )

    def __init__(self, existing: Sequence[str] = ()) -> None:
        self.existing = set(existing)

    def recognizes(self, command: str) -> bool:
        return command.split()[:1] == ["fake-test"]

    def narrow(self, command: str, ids: Sequence[str], root: Path) -> str:
        return f"{command} --only {' '.join(ids)}" if ids and self.recognizes(command) else ""

    def stops_early(self, command: str) -> bool:
        return "--fail-fast" in command.split()

    def stops_explicitly(self, command: str) -> bool:
        return self.stops_early(command)

    def appendable(self, command: str) -> bool:
        return self.recognizes(command) and ";" not in command and "&&" not in command

    def lift_fail_fast(
        self, command: str, env: Mapping[str, str]
    ) -> tuple[str, dict[str, str]] | None:
        kept = " ".join(w for w in command.split() if w != "--fail-fast")
        return f"{kept} --no-fail-fast", dict(env)

    def hides_paths(self, command: str, env: Mapping[str, str], root: Path) -> bool:
        return "--ignore" in command

    def counts(self, text: str) -> dict[str, int]:
        found = {k: int(n) for n, k in re.findall(r"(\d+) (passed|failed|error)", text)}
        return found

    def tests_failed(self, evidence: Mapping[str, object]) -> bool:
        return evidence.get("exit") == 1

    def failures(self, text: str) -> list[dict[str, str]]:
        return [
            {"id": m["id"], "why": "", "kind": "FAILED"}
            for m in re.finditer(r"^FAILED (?P<id>\S+)", text, re.M)
        ]

    def report_env(self, env: Mapping[str, str], path: Path) -> dict[str, str]:
        return {}

    def unpassed(self, text: str, report: str, ids: Sequence[str]) -> dict[str, str]:
        seen = {name: word for word, name in re.findall(r"^(PASSED|FAILED) (\S+)", text, re.M)}
        words = {"PASSED": "", "FAILED": "failed"}
        why = {i: words[seen[i]] if i in seen else "not run" for i in ids}
        return {i: w for i, w in why.items() if w}

    def ran_nothing(self, text: str) -> bool:
        return re.search(r"(?<!\d)0 passed", text) is not None

    def unfiltered(self, command: str) -> str:
        return command

    def probe_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        return self.narrow(command, ids, root)

    def collect_command(self, command: str, ids: Sequence[str], root: Path) -> str:
        if not ids or not self.recognizes(command):
            return ""
        return f"{command} --list {' '.join(ids)}"

    def listed_ids(self, output: str) -> set[str]:
        return {ln.strip() for ln in output.splitlines() if ln.strip()}

    def file_of(self, test_id: str) -> str:
        return test_id

    def needs_listing(self, test_id: str) -> bool:
        return False

    def listing_is_exhaustive(self) -> bool:
        return False

    def locate(self, root: Path, test_id: str) -> str:
        return test_id if not self.existing or test_id in self.existing else ""

    def names(self, failed: str, wanted: str) -> bool:
        return failed == wanted

    def loosen(self, asked: Sequence[str]) -> list[str]:
        return list(asked)

    def not_found(self, evidence: Mapping[str, object]) -> bool:
        return evidence.get("exit") == _USAGE
