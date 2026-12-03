"""A FAKE `systemd-run` and `systemctl` for tests (shared by test_lane_unit.py and
test_ci_suite_scope.py): the suite never starts, stops or inspects a real unit of the host.

The fake `systemd-run` logs its argv (one line per call) to $FAKE_SD_LOG, refuses a unit named in
$FAKE_SD_TAKEN with systemd's own message and a unit name systemd would not accept (a space, a
parenthesis, a slash...), and otherwise execs the command after `--`, like the real
`systemd-run --scope` (same pid, command runs in the caller's environment). The fake `systemctl`
answers `show -p LoadState ... <unit>.scope` with `loaded` for a taken name, else `not-found`.
The scope listing exposes the same taken names as loaded units for doctor fixtures.
Like systemd >= 256 it expands `${VAR}` in the command's words (to nothing, with systemd's own
message on stderr) unless `--expand-environment=no` was passed: a caller that hands a shell line
over without the flag sees the line mangled here as on a current host (bug B76bbce9703).
With $FAKE_SD_KEEP set every unit the fake starts stays "taken" afterwards, like a scope that
failed and was not collected: the next run reusing the name is refused.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

FAKE_RUN = """#!/bin/sh
echo "$*" >> "$FAKE_SD_LOG"
unit=
expand=yes
for a in "$@"; do
  case "$a" in
    --unit=*) unit=${a#--unit=} ;;
    --expand-environment=no) expand=no ;;
    --) shift; break ;;
  esac
  shift
done
if [ "$expand" = yes ]; then
  n=$#
  while [ "$n" -gt 0 ]; do
    a=$1; shift; n=$((n - 1))
    case "$a" in
      *'${'*)
        echo "Invalid environment variable name evaluates to an empty string: $a" >&2
        a=$(printf '%s' "$a" | sed 's/[$][{][^}]*[}]//g') ;;
    esac
    set -- "$@" "$a"
  done
fi
if [ -n "$unit" ]; then
  case "$unit" in
    *[!A-Za-z0-9_.:@-]*)
      echo "Failed to start transient scope unit: Invalid unit name '$unit'." >&2
      exit 1 ;;
  esac
fi
if [ -n "$unit" ] && grep -qx "$unit" "$FAKE_SD_TAKEN" 2>/dev/null; then
  echo "Failed to start transient scope unit: Unit $unit.scope was already loaded or has a fragment file." >&2
  exit 1
fi
if [ -n "$unit" ] && [ -n "$FAKE_SD_KEEP" ]; then
  echo "$unit" >> "$FAKE_SD_TAKEN"   # a scope that stays loaded after its command (a failed one)
fi
exec "$@"
"""

FAKE_CTL = """#!/bin/sh
echo "systemctl $*" >> "$FAKE_SD_LOG"
if [ "$*" = "--user list-units --type=scope --all --no-legend" ]; then
  [ -r "$FAKE_SD_TAKEN" ] || exit 1
  while IFS= read -r unit || [ -n "$unit" ]; do
    [ -n "$unit" ] && printf '%s.scope loaded active running fixture\\n' "$unit"
  done < "$FAKE_SD_TAKEN"
  exit 0
fi
last=
for a in "$@"; do last=$a; done
unit=${last%.scope}
if grep -qx "$unit" "$FAKE_SD_TAKEN" 2>/dev/null; then echo loaded; else echo not-found; fi
"""


def _exe(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Put the fakes first on PATH; returns (log file, taken file)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    _exe(bindir / "systemd-run", FAKE_RUN)
    _exe(bindir / "systemctl", FAKE_CTL)
    log, taken = tmp_path / "sd.log", tmp_path / "sd.taken"
    log.write_text("", encoding="utf-8")
    taken.write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SD_LOG", str(log))
    monkeypatch.setenv("FAKE_SD_TAKEN", str(taken))
    return log, taken
