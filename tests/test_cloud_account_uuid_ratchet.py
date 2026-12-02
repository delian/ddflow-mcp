"""B-published-account-uuids / D-keep-published-cloud-ids: pin gitleaks and ratchet cloud UUIDs.

Operator decision D-keep-published-cloud-ids (2026-12-01): do NOT scrub or rewrite history;
the already-published cloud account/org UUIDs stay in `.ddflow/blobs/`. Prevention:
1. `.pre-commit-config.yaml` pins gitleaks (matching CI's `GITLEAKS_VERSION`),
2. `.gitleaks.toml` defines `cloud-account-identity-uuid` (excusing only obvious placeholders),
3. This ratchet test fails if any NEW tracked file holds a cloud account/org UUID while
   allowlisting the existing `.ddflow/blobs/` files in `tests/published_account_uuids_baseline.txt`
   so the count may only shrink.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
import uuid
from pathlib import Path

import pytest
from _gitleaks import find as _gitleaks
from _gitleaks import skip_reason

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "published_account_uuids_baseline.txt"
_ACCT_KEY = "CLAUDE_CODE_BRIDGE_OWNER_" + "ACCOUNT_" + "UUID"
_ORG_KEY = "CLAUDE_CODE_BRIDGE_OWNER_" + "ORG_" + "UUID"


def _load_gitleaks_config() -> dict:
    return tomllib.loads((ROOT / ".gitleaks.toml").read_text("utf-8"))


def _identity_rule() -> dict:
    cfg = _load_gitleaks_config()
    matches = [r for r in cfg.get("rules", []) if r.get("id") == "cloud-account-identity-uuid"]
    assert len(matches) == 1, "cloud-account-identity-uuid rule missing from .gitleaks.toml"
    return matches[0]


def _compile_rule(rule: dict) -> tuple[re.Pattern[str], list[re.Pattern[str]]]:
    rx = re.compile(rule["regex"])
    excused = [
        re.compile(pat) for al in rule.get("allowlists", []) for pat in al.get("regexes", [])
    ]
    return rx, excused


def _has_non_placeholder_identity_uuid(
    text: str, rx: re.Pattern[str], excused: list[re.Pattern[str]]
) -> bool:
    for match in rx.finditer(text):
        snippet = match.group(0)
        if not any(ex.search(snippet) for ex in excused):
            return True
    return False


def _read_baseline(path: Path = BASELINE) -> set[str]:
    lines = path.read_text("utf-8").splitlines()
    return {line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")}


def _isolated_git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"}
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    return env


def _find_ratchet_violations(
    repo: Path,
    rx: re.Pattern[str],
    excused: list[re.Pattern[str]],
    allowlist: set[str],
) -> list[str]:
    env = _isolated_git_env()
    raw = subprocess.check_output(["git", "-C", str(repo), "ls-files", "-s", "-z"], env=env)
    to_scan: list[tuple[str, str]] = []
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        meta, _, path_bytes = entry.partition(b"\t")
        rel = path_bytes.decode("utf-8", errors="replace")
        if rel in allowlist:
            continue
        parts = meta.decode("ascii", errors="replace").split()
        if len(parts) < 2 or parts[0] == "160000":  # skip gitlinks/submodules
            continue
        to_scan.append((parts[1], rel))
    if not to_scan:
        return []
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha, _ in to_scan).encode("ascii"),
        capture_output=True,
        check=True,
        env=env,
    )
    buf = proc.stdout
    pos = 0
    unexpected: list[str] = []
    for _, rel in to_scan:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].decode("ascii", errors="replace").split()
        pos = nl + 1
        if len(header) >= 3 and header[1] == "blob":
            size = int(header[2])
            blob = buf[pos : pos + size]
            pos += size + 1  # trailing LF
            text = blob.decode("utf-8", errors="ignore")
            if _has_non_placeholder_identity_uuid(text, rx, excused):
                unexpected.append(rel)
    return sorted(unexpected)


def test_gitleaks_hook_is_pinned_and_matches_ci() -> None:
    hook_text = (ROOT / ".pre-commit-config.yaml").read_text("utf-8")
    hook_match = re.search(r"github\.com/zricethezav/gitleaks/v8@v(\d+\.\d+\.\d+)", hook_text)
    assert hook_match, "pre-commit gitleaks version pin is missing"

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    ci_match = re.search(r"^\s*GITLEAKS_VERSION:\s*['\"]?(\d+\.\d+\.\d+)['\"]?\s*$", ci_text, re.M)
    assert ci_match, "CI GITLEAKS_VERSION pin is missing"
    assert hook_match.group(1) == ci_match.group(1)


def test_gitleaks_config_defines_cloud_account_identity_uuid_rule() -> None:
    rule = _identity_rule()
    assert rule.get("keywords"), "cloud-account-identity-uuid should declare keywords"
    rx, excused = _compile_rule(rule)
    assert _has_non_placeholder_identity_uuid(f"{_ACCT_KEY}={uuid.uuid4()}", rx, excused)
    assert _has_non_placeholder_identity_uuid(f"{_ORG_KEY}={uuid.uuid4()}", rx, excused)
    assert _has_non_placeholder_identity_uuid(f"account: {uuid.uuid4()}", rx, excused)
    assert _has_non_placeholder_identity_uuid(
        f'{{"organization": {{"uuid": "{uuid.uuid4()}"}}}}', rx, excused
    )
    assert _has_non_placeholder_identity_uuid(
        f'{{"env":"{{\\"{_ORG_KEY}\\":\\"{uuid.uuid4()}\\"}}"}}', rx, excused
    )
    assert _has_non_placeholder_identity_uuid(f"{{'{_ACCT_KEY}': '{uuid.uuid4()}'}}", rx, excused)
    assert _has_non_placeholder_identity_uuid(f"account_uuids:\n  - {uuid.uuid4()}", rx, excused)
    assert not _has_non_placeholder_identity_uuid(
        f"{_ACCT_KEY}=00000000-0000-0000-0000-000000000000", rx, excused
    )
    assert not _has_non_placeholder_identity_uuid(
        f"tenant: acme\nresource_uuid: {uuid.uuid4()}", rx, excused
    )


def test_baseline_contains_only_existing_ddflow_blobs() -> None:
    allowlist = _read_baseline()
    assert allowlist, "expected existing .ddflow/blobs entries in baseline"
    non_blobs = [p for p in allowlist if not p.startswith(".ddflow/blobs/")]
    assert not non_blobs, f"only .ddflow/blobs/ files may be allowlisted: {non_blobs[:5]}"


def test_no_new_tracked_file_holds_a_cloud_account_or_org_uuid() -> None:
    rule = _identity_rule()
    rx, excused = _compile_rule(rule)
    allowlist = _read_baseline()
    unexpected = _find_ratchet_violations(ROOT, rx, excused, allowlist)
    assert not unexpected, (
        "New tracked file(s) contain a cloud account/org UUID "
        "(do not add new files to the baseline): " + ", ".join(unexpected)
    )


def test_ratchet_fails_on_new_tracked_file_and_allows_shrinking(tmp_path: Path) -> None:
    rule = _identity_rule()
    rx, excused = _compile_rule(rule)

    env = _isolated_git_env()
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True, env=env)
    (tmp_path / ".ddflow" / "blobs").mkdir(parents=True)
    old_blob = ".ddflow/blobs/old.json"
    (tmp_path / old_blob).write_text(f"{_ACCT_KEY}={uuid.uuid4()}\n", "utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-qm", "init", "--no-verify"], check=True, env=env
    )

    allowlist = {old_blob, ".ddflow/blobs/retired.json"}
    assert _find_ratchet_violations(tmp_path, rx, excused, allowlist) == []

    # Adding a new tracked file with a cloud account UUID fails the ratchet.
    new_file = "notes/leaked.txt"
    (tmp_path / "notes").mkdir()
    (tmp_path / new_file).write_text(f"{_ORG_KEY}={uuid.uuid4()}\n", "utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-qm", "leak", "--no-verify"], check=True, env=env
    )
    assert _find_ratchet_violations(tmp_path, rx, excused, allowlist) == [new_file]


@pytest.mark.skipif(_gitleaks() is None, reason=skip_reason())
def test_gitleaks_binary_blocks_new_account_and_org_uuids_but_allows_placeholders(
    tmp_path: Path,
) -> None:
    _identity_rule()
    gitleaks = _gitleaks() or ""
    cmd = [gitleaks, "dir", "--no-banner", "--redact", "--config", str(ROOT / ".gitleaks.toml")]

    leak_dir = tmp_path / "leak"
    (leak_dir / ".ddflow" / "blobs").mkdir(parents=True)
    (leak_dir / ".ddflow" / "blobs" / "new.json").write_text(
        f"{_ACCT_KEY}={uuid.uuid4()}\n{_ORG_KEY}={uuid.uuid4()}\n", "utf-8"
    )
    hit = subprocess.run([*cmd, str(leak_dir)], capture_output=True, text=True, check=False)
    assert hit.returncode == 1, hit.stderr

    safe_dir = tmp_path / "safe"
    safe_dir.mkdir()
    (safe_dir / "fixture.py").write_text(
        f'{_ACCT_KEY} = "00000000-0000-0000-0000-000000000000"\n'
        '"accountUuid": "11111111-2222-3333-4444-555555555555"\n',
        "utf-8",
    )
    ok = subprocess.run([*cmd, str(safe_dir)], capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stdout + ok.stderr
