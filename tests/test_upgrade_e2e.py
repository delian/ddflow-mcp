"""B-upgrade.7-docs-e2e: an old project goes through plan -> apply -> doctor -> replay.

The old projects are the committed fixtures a real release built (tests/fixtures/releases/<ver>/
project, populated logs). Everything runs on throwaway tmp dirs through the CLI, as an operator
would. A fresh `init` is the up-to-date control: its plan is empty. The documentation the
upgrade needs is asserted here too, and none of it may name a repository of this project's own.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from _consent import grant
from conftest import run_cli
from readme_corpus import readme_corpus

ROOT = Path(__file__).resolve().parents[1]
RELEASES = ROOT / "tests" / "fixtures" / "releases"
VERSIONS = sorted(p.name for p in RELEASES.iterdir() if (p / "meta.json").is_file())
AGENT = "e2e-upgrader"

assert VERSIONS, "no release fixtures under tests/fixtures/releases: the e2e would vanish"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t.invalid", *args],
        check=True,
        capture_output=True,
    )


def _json(out: str) -> dict:
    return json.JSONDecoder().raw_decode(out)[0]


@pytest.fixture(params=VERSIONS)
def old(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    root = _project(request.param, tmp_path)
    grant(root, "settings.json")  # an agent upgrades it, with the operator's consent
    _git(root, "add", "-A")
    _git(root, "commit", "--quiet", "--no-verify", "-m", "consent")
    return root


def _project(version: str, tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    shutil.copytree(RELEASES / version / "project", root)
    _git(root, "init", "--quiet", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "--quiet", "--no-verify", "-m", "fixture")
    return root


def test_old_project_upgrades_end_to_end(old: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(
        "DDFLOW_MCP_TOOLS", raising=False
    )  # the suite pins it; an env value is not the project's
    code, out, err = run_cli(old, "upgrade", "--plan", agent=AGENT)
    assert code == 1 and "Traceback" not in err, (code, out, err)
    assert "upgrade item(s) pending" in out

    code, out, err = run_cli(old, "--json", "upgrade", "--apply", agent=AGENT)
    assert code in (0, 3) and "Traceback" not in err, (code, out, err)
    applied = _json(out)["applied"]
    assert applied["failed"] == 0 and applied["unavailable"] == 0, applied
    if code == 3:  # a value the old release's operator set: only the operator accepts it
        keys = [r["key"] for r in applied["results"] if r["status"] == "refused"]
        assert keys
        flags = [f for k in keys for f in ("--confirm", k)]
        code, out, err = run_cli(
            old, "upgrade", "--apply", *flags, "--reason", "e2e: accepted", agent=AGENT
        )
        assert code == 0, (code, out, err)

    code, out, err = run_cli(old, "upgrade", "--plan", agent=AGENT)
    assert code == 0 and "Up to date" in out, (code, out, err)

    code, out, err = run_cli(old, "doctor", agent=AGENT)
    assert code == 0 and "Healthy." in out, (code, out, err)

    code, out, err = run_cli(old, "replay", "--verify", agent=AGENT)
    assert code == 0 and "Traceback" not in err, (code, out, err)

    code, out, err = run_cli(old, "upgrade", "--apply", agent=AGENT)  # idempotent
    assert code == 0, (code, out, err)


def test_without_consent_only_the_first_write_waits(tmp_path: Path) -> None:
    """No release before the hooks wrote `.claude/settings.json`, so an agent's upgrade asks; what
    ddflow wrote before is upgraded, and a person's own upgrade is the consent."""
    root = _project(VERSIONS[0], tmp_path)
    code, out, err = run_cli(root, "--json", "upgrade", "--apply", agent=AGENT)
    results = _json(out)["applied"]["results"]
    waits = [r for r in results if r["category"] == "hooks"]
    assert code == 3 and waits and {r["status"] for r in waits} == {"refused"}, (out, err)
    assert all("managed_files_consent" in r["detail"] for r in waits)
    assert [r for r in results if r["category"] == "instructions" and r["status"] == "applied"]
    assert not (root / ".claude" / "settings.json").exists()

    code, out, err = run_cli(root, "--json", "upgrade", "--apply")
    assert not [r for r in _json(out)["applied"]["results"] if r["detail"].startswith("ddflow has")]
    assert (root / ".claude" / "settings.json").is_file(), (code, out, err)


def test_fresh_init_has_an_empty_plan(tmp_path: Path) -> None:
    _git(tmp_path, "init", "--quiet", "-b", "main")
    code, out, err = run_cli(tmp_path, "init", agent=AGENT)
    assert code == 0, (code, out, err)
    code, out, err = run_cli(tmp_path, "upgrade", "--plan", agent=AGENT)
    assert code == 0 and "nothing to upgrade" in out, (code, out, err)


def _section(text: str, heading: str) -> str:
    """The body of a `### heading` section: to the next heading of level 1-3 outside a fence."""
    lines, body, found, fenced = text.splitlines(), [], False, False
    for line in lines:
        if line.startswith("```"):
            fenced = not fenced
        if found:
            if not fenced and re.match(r"#{1,3} ", line):
                break
            body.append(line)
        elif line == f"### {heading}":
            found = True
    assert found, f"README has no section {heading!r}"
    return "\n".join(body)


def test_readme_explains_the_upgrade_and_both_backup_options() -> None:
    readme = readme_corpus()
    whole = _section(readme, "Upgrading a project: the whole picture")
    for needle in ("--plan", "--apply", "--confirm", "--restore", "git revert", "merge=union"):
        assert needle in whole, needle
    applying = _section(readme, "Applying an upgrade")
    assert "Backups: local or snapshot" in applying
    for needle in ("`local` (default)", "`snapshot`", "--snapshot", "backup_keep", "--restore"):
        assert needle in applying, needle


def test_recovery_doc_points_at_the_upgrade_path() -> None:
    text = (ROOT / "docs" / "RECOVERY.md").read_text(encoding="utf-8")
    assert "no migration path" not in text
    assert "ddflow upgrade --apply" in text


def test_upgrade_docs_and_templates_name_no_repository_of_this_project() -> None:
    readme = readme_corpus()
    texts = [
        _section(readme, "Upgrading a project: the whole picture"),
        _section(readme, "Applying an upgrade"),
        (ROOT / "docs" / "RECOVERY.md").read_text(encoding="utf-8"),
    ]
    templates = sorted((ROOT / "ddflow/templates/upgrade").rglob("*.toml"))
    assert templates, "no upgrade templates found: this check would read nothing"
    texts += [p.read_text(encoding="utf-8") for p in templates]
    texts += [(ROOT / "ddflow/templates/drivers/implement-phase.md").read_text(encoding="utf-8")]
    pattern = re.compile(r"run_nemo_run|home-simulator|home_simulator|/home/\w+/src", re.I)
    for t in texts:
        assert not pattern.search(t), pattern.search(t)
