"""Bug Bebdfbf0db2: five published event-log findings are cleared by per-commit fingerprints.

Operator 2026-12-02 ("those are test keys, they are acceptable", decision
D-gitleaks-testkeys-2026-12-02) accepted exactly five gitleaks findings in two published
commits. They are excused by one full fingerprint each in `.gitleaksignore` (commit:path:rule:
line), never by a pattern, rule or path allowlist. The tests pin that the entries are exactly
those five, that they are what clears the two commits, and that the CI range is clean.
The bug's "seven" reports are five locations: two lines match twice, and gitleaks gives both
reports of a line the same fingerprint, so five entries clear all seven. Like `_gitleaks.py` and
`test_gitleaks_allowlist_fixtures.py`, this test drives the real binaries (tests sit outside the
ports-and-adapters layers; the scans skip when gitleaks or their commits are absent, the
fingerprint checks always run).
Operator 2026-12-26 (Q5eead2c511, "narrow exception for that commit") accepted one finding more, in
the unpushed commit 87f8dfec69: the same way, one full fingerprint.
No secret value is read, printed or stored: scans run with `--redact`, results are counted.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest
from _gitleaks import find as _gitleaks
from _gitleaks import skip_reason

ROOT = Path(__file__).resolve().parents[1]
_C1 = "ca9b217ca11acd0caa68d5feb18d2417b518f067"
_C2 = "01e9ad025870ea5925fc0c34bc71c1a815075df0"
_RULE = "generic-api-key"
_BL = ".ddflow/events/bl171-b175-b179.jsonl"
_BF = ".ddflow/events/bf-2.jsonl"
_FINGERPRINTS = {
    f"{_C1}:{_BL}:{_RULE}:86",
    f"{_C2}:{_BF}:{_RULE}:561",
    f"{_C2}:{_BF}:{_RULE}:564",
    f"{_C2}:{_BF}:{_RULE}:565",
    f"{_C2}:{_BF}:{_RULE}:567",
}
_C3 = "87f8dfec69dfd7f20fc936fee7808dab1bf68203"
_C3_FILE = ".ddflow/events/impl-fastanswers.jsonl"
_C3_RULE = "cloud-account-identity-uuid"
_C3_LINE = 835
_CI_RANGE = "3e6fc8137c..811e5e6a2c60"


def _entries() -> set[str]:
    out = set()
    for raw in (ROOT / ".gitleaksignore").read_text("utf-8").splitlines():
        entry = raw.strip()
        if entry and not entry.startswith("#"):
            out.add(entry)
    return out


def _have(*revs: str) -> bool:
    return all(
        subprocess.run(
            ["git", "cat-file", "-e", f"{r}^{{commit}}"], cwd=ROOT, capture_output=True
        ).returncode
        == 0
        for r in revs
    )


def _scan(log_opts: str, ignore: Path | None = None, source: Path = ROOT) -> int:
    binary = _gitleaks()
    r = subprocess.run(
        [
            binary,
            "git",
            "--no-banner",
            "--redact",
            "--config",
            str(ROOT / ".gitleaks.toml"),
            *(["--gitleaks-ignore-path", str(ignore)] if ignore else []),
            "--log-opts",
            log_opts,
            "--exit-code",
            "7",
        ],
        cwd=source,
        capture_output=True,
        check=False,
    )
    assert r.returncode in (0, 7), r.stderr.decode("utf-8", "replace")[-300:]
    return r.returncode


def test_the_five_findings_are_named_by_full_fingerprint():
    assert _FINGERPRINTS <= _entries()
    for e in _entries() & _FINGERPRINTS:
        assert "*" not in e and e.count(":") >= 3


def test_the_ignore_file_adds_nothing_else_for_these_commits():
    extra = {e for e in _entries() if e.startswith((_C1, _C2))} - _FINGERPRINTS
    assert not extra, "only the five operator-accepted locations may be excused"


@pytest.mark.skipif(_gitleaks() is None, reason=skip_reason())
@pytest.mark.skipif(not _have(_C1, _C2), reason="the two published commits are not in this clone")
def test_the_entries_are_what_clears_the_two_commits(tmp_path):
    opts = f"--no-walk=unsorted {_C1} {_C2}"
    # a checkout-less shared clone has no .gitleaksignore of its own: the entries are absent
    bare = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(bare)], check=True
    )
    assert _scan(opts, source=bare) == 7, "without the entries the findings must still be reported"
    assert _scan(opts, ROOT / ".gitleaksignore") == 0


@pytest.mark.skipif(_gitleaks() is None, reason=skip_reason())
@pytest.mark.skipif(
    not _have("3e6fc8137c", "811e5e6a2c60"), reason="the CI range is not in this clone"
)
def test_the_ci_range_has_no_leaks():
    assert _scan(_CI_RANGE, ROOT / ".gitleaksignore") == 0


def test_the_account_id_commit_is_excused_by_exactly_one_fingerprint():
    """Neither a second entry for the commit, nor one that names the file or the rule without a
    commit (gitleaks applies that form to every commit)."""
    named = {e for e in _entries() if e.startswith(_C3) or _C3_FILE in e or _C3_RULE in e}
    assert named == {f"{_C3}:{_C3_FILE}:{_C3_RULE}:{_C3_LINE}"}


@pytest.mark.skipif(_gitleaks() is None, reason=skip_reason())
@pytest.mark.skipif(not _have(_C3), reason="the account id commit is not in this clone")
def test_the_entry_is_what_clears_the_account_id_commit(tmp_path):
    bare = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(bare)], check=True
    )
    opts = f"--no-walk {_C3}"
    assert _scan(opts, source=bare) == 7, "without the entry the finding must still be reported"
    assert _scan(opts, ROOT / ".gitleaksignore") == 0


@pytest.mark.skipif(_gitleaks() is None, reason=skip_reason())
def test_a_new_account_id_on_the_excused_line_of_the_excused_file_is_still_caught(tmp_path):
    """The entry excuses one commit: the same rule, file and line in any other one still fires."""
    repo = tmp_path / "repo"
    shard = repo / _C3_FILE
    shard.parent.mkdir(parents=True)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]

    def commit(value: str) -> None:
        shard.write_text("{}\n" * (_C3_LINE - 1) + f'{{"account_uuid": "{value}"}}\n', "utf-8")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-q", "--no-verify", "-m", "x"], check=True)

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    commit("00000000-0000-0000-0000-000000000000")
    assert _scan("HEAD", ROOT / ".gitleaksignore", repo) == 0, "a placeholder is no finding"
    commit(str(uuid.uuid4()))
    assert _scan("HEAD", ROOT / ".gitleaksignore", repo) == 7
