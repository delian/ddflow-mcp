"""The repository ships generic: nobody's own services are committed.

Operator, 2026-09-29: the critic LLM, roborev and companion configurations stay local to
whoever runs the project, and are never pushed -- ddflow recommends services, it does
not hand a new user someone else's. They live in git-ignored files that ddflow reads
last, under the git-ignored `.ddflow/local/` (`reviewers.toml`, `gates.toml`).

This is the check that holds every agent to it, because every agent's unit_tests gate
runs it: a private-network address in a tracked file, or a reviewer in the committed
config, fails the suite.
"""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ddflow.core.redact import redact_network

ROOT = Path(__file__).resolve().parents[1]

#: Not scanned: the event log is history, and verbatim operator words; session-prompt
#: redaction covers it going forward (B-local-config), and history is not rewritten here.
#: A FILE exemption, if one is ever needed, goes in EXEMPT_FILES as an exact path -- an
#: exemption for one file never covers its neighbours.
EXEMPT_DIRS = (".ddflow/events/",)
EXEMPT_FILES: frozenset[str] = frozenset()

#: Made-up addresses, each allowed ONLY in the file that uses it as a fixture: the same
#: address anywhere else is a host like any other.
EXAMPLES = {
    # a fabricated container-host address; spelled in pieces, as every address in this
    # file is, because the check scans this file too
    "tests/test_container.py": {"10.0.0" + ".5"},
    # redaction/boundary fixtures: each test still asserts the address does NOT leak
    # through, so the literal is a fixture here, never a committed host.
    "tests/test_export_security.py": {"10.1.2" + ".3"},
    # a documentation address (RFC 5737 TEST-NET-1) in a route-catalog fixture
    "tests/test_kilo_run_stream.py": {"192.0.2" + ".7"},
    "tests/test_harness_cli_drivers.py": {
        "10.0.0" + ".5",
        "10.1.2" + ".3",
        "10.9.8" + ".7",
        "192.168.0" + ".9",
    },
    "tests/test_model_catalog.py": {"10.0.0" + ".5"},
    "tests/test_swarm_remote.py": {"192.168.4" + ".5"},
    "tests/test_swarm_seedpack.py": {"192.168.77" + ".33"},
}

#: A dotted quad not glued to more digits or octets. A full stop that ENDS a sentence
#: ("the host is at 10.x.y.z.") is punctuation; only a dot followed by a digit
#: disqualifies.
_IPV4 = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?!\d|\.\d)")
#: Candidate IPv6 text: hex groups with at least two colons. Parsing decides.
_IPV6 = re.compile(r"(?<![\w:])([0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7})(?![\w:])")


def _scanned(path: str) -> bool:
    return path not in EXEMPT_FILES and not path.startswith(EXEMPT_DIRS)


def _tracked() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True
    ).stdout
    return [p for p in out.decode("utf-8", "surrogateescape").split("\0") if p]


def _private_addresses(text: str, *, path: str = "") -> set[str]:
    allowed = EXAMPLES.get(path, set())
    found = set()
    candidates = [(m.group(1), ipaddress.IPv4Address) for m in _IPV4.finditer(text)]
    candidates += [(m.group(1), ipaddress.IPv6Address) for m in _IPV6.finditer(text)]
    for raw, kind in candidates:
        try:
            ip = kind(_unpad(raw) if kind is ipaddress.IPv4Address else raw)
        except ValueError:
            continue
        # Loopback is the documented default for a local endpoint; the unspecified
        # address ("any interface") is not a host, and neither is the rest of 0.0.0.0/8
        # ("this network"), where four-part version tags land (B22d5dde6b9).
        if ip.is_loopback or ip.is_unspecified or raw in allowed or _this_network(ip):
            continue
        if ip.is_private or ip.is_link_local:
            found.add(raw)
    return found


def _unpad(raw: str) -> str:
    """Drop leading zeros per octet: ipaddress rejects a padded octet (172, 16, 001, 1), which is still a
    private host to every human and tool that reads it (Bdb8b195284). The original text
    is what gets reported."""
    return ".".join(part.lstrip("0") or "0" for part in raw.split("."))


def _this_network(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return ip.version == 4 and ip.packed[0] == 0


def test_no_tracked_file_names_a_private_network_host():
    hits = {}
    for path in _tracked():
        if not _scanned(path):
            continue
        try:
            text = (ROOT / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found = _private_addresses(text, path=path)
        if found:
            hits[path] = sorted(found)
    assert not hits, (
        f"private-network hosts in committed files: {hits}. A host is somebody's own "
        "service: put it in a git-ignored local file (.ddflow/local/reviewers.toml, "
        ".ddflow/local/gates.toml, the git-ignored .roborev.toml)."
    )


def test_the_committed_config_names_no_reviewer():
    data = tomllib.loads((ROOT / ".ddflow" / "config.toml").read_text(encoding="utf-8"))
    assert not data.get("reviewer"), (
        "a [[reviewer]] in the committed .ddflow/config.toml ships one person's endpoint "
        "to every clone; it belongs in the git-ignored .ddflow/local/reviewers.toml"
    )


def test_the_local_files_are_ignored():
    for path in (
        ".ddflow/local/reviewers.toml",
        ".ddflow/local/gates.toml",
        ".ddflow/reviewers.toml",
        ".roborev.toml",
    ):
        r = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", path])
        assert r.returncode == 0, f"{path} is not git-ignored, so it would be committed"


def _ip(*parts: int) -> str:
    """An address built at run time, so this file -- which the check also scans -- holds
    no dotted literal of its own and needs no exemption."""
    return ".".join(map(str, parts))


def test_the_address_check_can_see_one():
    """The check above passing means nothing unless it can fail."""
    lan, home, corp = _ip(10, 220, 1, 8), _ip(192, 168, 0, 4), _ip(172, 16, 9, 9)
    assert _private_addresses(f'base_url = "http://{lan}:8000/v1"') == {lan}
    assert _private_addresses(f"{home} and {corp}") == {home, corp}
    benign = (
        f"{_ip(127, 0, 0, 1)}:8000, {_ip(0, 0, 0, 0)}, version {_ip(1, 2, 3, 4)}, {_ip(8, 8, 8, 8)}"
    )
    assert _private_addresses(benign) == set()
    # Regressions (LAN critic on B-local-config-repo): each was a way past the check.
    assert _private_addresses(f"The critic is at {lan}.") == {lan}, "a sentence's full stop"
    ula, link = "fd" + "00::1", "fe" + "80::2"
    assert _private_addresses(f"base_url = http://[{ula}]:8000/v1 or {link}") == {ula, link}
    assert _private_addresses(":" + ":1 is loopback, 12:30:45 is a time") == set()


def test_a_zero_padded_private_address_is_still_seen():
    """Bug Bdb8b195284: ipaddress rejects a zero-padded octet, and the check skipped it
    silently, so a private address written that way would be committed."""
    padded_corp = ".".join(("172", "16", "001", "1"))
    padded_ten = ".".join(("010", "0", "0", "1"))
    padded_home = ".".join(("192", "168", "000", "004"))
    assert _private_addresses(f"{padded_corp} {padded_ten} {padded_home}") == {
        padded_corp,
        padded_ten,
        padded_home,
    }
    # Padding does not turn a public or loopback address private.
    assert _private_addresses(".".join(("008", "008", "8", "8"))) == set()
    assert _private_addresses(".".join(("127", "000", "0", "1"))) == set()


def test_an_exemption_is_exactly_the_path_it_names(monkeypatch):
    fixture = _ip(10, 0, 0, 5)
    assert _private_addresses(fixture, path="tests/test_container.py") == set()
    assert _private_addresses(fixture, path=".ddflow/config.toml") == {fixture}
    assert _scanned(".ddflow/events/x.jsonl") is False
    # With no file exemption today, drive the rule through a test-local one: it must
    # cover exactly its path, never a neighbour that shares the prefix.
    monkeypatch.setattr(sys.modules[__name__], "EXEMPT_FILES", frozenset({"local.toml"}))
    assert _scanned("local.toml") is False
    assert _scanned("local.toml.example") is True


def test_a_four_part_version_is_not_a_host():
    """Bug B22d5dde6b9: shellcheck-py's release tag parses as an address in 0.0.0.0/8,
    which `ipaddress` calls private -- but "this network" is never a service's address,
    so pinning that hook failed the suite. Real private hosts are still caught."""
    tag = "v" + _ip(0, 11, 0, 1)
    assert _private_addresses(f"rev: {tag}") == set()
    assert _private_addresses(f"rev: {tag}, host {_ip(10, 0, 0, 7)}") == {_ip(10, 0, 0, 7)}


#: Events written before write-time redaction reached every field (bug Ba2df74d558,
#: D-event-log-redaction-forward) carry LAN addresses in recorded text. Pushed history is
#: not rewritten, so those stay; every event stamped later is scanned, and one that leaks
#: fails here. Write-time redaction of every kind landed 2026-10-08 06:22Z (B5deba76d04); the last
#: known leaks are 2026-10-08 04:10Z, before it.
_HOST_RE = r"[\w.-]+\.(?:lan|local|internal|home\.arpa)\b"
EVENT_LOG_CLEAN_FROM = "2026-10-09T00:00:00Z"


def _stamp(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(UTC)


def _event_log_leaks(root: Path = ROOT, since: str = EVENT_LOG_CLEAN_FROM) -> dict[str, list[str]]:
    """Lines of events stamped at or after `since` that `core.redact.redact_network` (the
    rules the write path applies: private IPv4/IPv6 and private host names) would still
    change. Raises when there is no shard to scan: an absent log must not read as a clean one."""
    shards = sorted((root / ".ddflow" / "events").rglob("*.jsonl"))
    assert shards, "no event shards to scan"
    hits: dict[str, list[str]] = {}
    for shard in shards:
        text = shard.read_text(encoding="utf-8", errors="replace")
        for n, line in enumerate(text.splitlines(), 1):
            try:
                ts = str(json.loads(line).get("ts", ""))
                if ts and _stamp(ts) < _stamp(since):
                    continue
            except ValueError:
                pass
            if redact_network(line) != line:
                hits[f"{shard.name}:{n}"] = sorted(
                    _private_addresses(line) | set(re.findall(_HOST_RE, line))
                )
    return hits


def test_no_new_event_names_a_private_network_host():
    hits = _event_log_leaks()
    assert not hits, (
        f"private-network hosts in events written since {EVENT_LOG_CLEAN_FROM}: {hits}. "
        "The write path (EventLog._write -> core.redact.redact_event_data) must redact them."
    )


def test_the_event_log_scan_can_see_one(tmp_path):
    lan = _ip(10, 220, 1, 8)
    events = tmp_path / ".ddflow" / "events"
    events.mkdir(parents=True)
    old = f'{{"ts": "2026-09-01T00:00:00Z", "data": {{"text": "{lan}"}}}}'
    new = f'{{"ts": "2026-10-20T00:00:00Z", "data": {{"url": "http://{lan}:80"}}}}'
    (events / "a.jsonl").write_text(old + "\n" + new + "\n")
    assert _event_log_leaks(tmp_path) == {"a.jsonl:2": [lan]}
    # a millisecond after the cutover is after it; a private host name and an absent log count
    host = "nas" + ".home.arpa"
    ms = f'{{"ts": "2026-10-09T00:00:00.001Z", "data": {{"text": "see {host}"}}}}'
    (events / "a.jsonl").write_text(ms + "\n")
    assert _event_log_leaks(tmp_path) == {"a.jsonl:1": [host]}
    with pytest.raises(AssertionError, match="no event shards"):
        _event_log_leaks(tmp_path / "nowhere")
