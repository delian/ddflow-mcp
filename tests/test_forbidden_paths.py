"""The event log is protected by its PATH, not one flag spelling (B8844810c49).

Every refuse row was ALLOWED by the guard before the fix. Nothing here runs a command: the rows
go through `forbidden.check` alone. The allow rows are the look-alikes that must stay allowed.
"""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import forbidden as FB

P = ".dd" + "flow"  # the protected directory


def _check(cmd: str, env: dict | None = None):
    return FB.check(cmd, Config(), env=env or {}, cwd="/tmp")


REFUSED = [
    # the same recursive force delete, spelled with separate or long flags
    f"rm -r -f {P}",
    f"rm -f -r {P}",
    f"rm -rf {P}",
    f"rm -fr {P}",
    f"rm -r -f ./{P}/events",
    f"rm --recursive --force {P}",
    f"rm -r --force {P}",
    f"rm --recursive -f {P}/events",
    f"rm -v -r -f {P}",
    f"rm -Rf {P}",
    f"rm -r {P}/events/../..",
    f"rm -r {P}/..",
    f"rm -r {P}/../../x/..",
    f"rm -r {P}/../scratch/..",
    f"rm -r {P}/local/../events/a.jsonl",
    f"rm -rf ./{P}/local/../events/a.jsonl",
    f"mv {P}/local/../events /tmp/x",
    f"git clean -femaint.notes -d {P}",
    f"git clean -f -e keep.n {P}/events",
    f"rm -R -f {P}/events",
    f"rm -r {P}",
    f"rm --recursive {P}/events",
    f"rm {P}/events/a.jsonl",
    f"find {P} -exec rm {{}} +",
    f"find {P}/events -exec mv {{}} /tmp \\;",
    f"rm -r -f -- {P}",
    f"sudo rm -r -f {P}",
    f"{{ rm -r -f {P}; }}",
    f"bash -lc 'rm -r -f {P}'",
    f"find . -exec rm -r -f {P} \\;",
    # move, unlink, shred, truncate: the log is gone or emptied without an rm
    f"mv {P} /tmp/x",
    f"mv ./{P}/events /tmp/x",
    f"mv -f {P}/events/a.jsonl /tmp/a.jsonl",
    f"mv /tmp/x {P}/events/a.jsonl",
    f"unlink {P}/events/a.jsonl",
    f"shred -u {P}/events/a.jsonl",
    f"shred -n 3 -z {P}/events/a.jsonl",
    f"truncate -s 0 {P}/events/a.jsonl",
    f"truncate --size=0 ./{P}/events/a.jsonl",
    "mv ~/x/" + P + " /tmp/x",
    f"mv $HOME/x/{P}/events /tmp/x",
    f"if true; then mv {P} /tmp/x; fi",
    f"eval 'unlink {P}/events/a.jsonl'",
    # find deletes under the log; git clean sweeps it
    f"find {P} -delete",
    f"find ./{P}/events -name '*.jsonl' -delete",
    f"find {P} -type f -exec shred -u {{}} \\;",
    f"find x {P} -delete",
    f"git clean -fdx {P}",
    f"git clean -f -d -x -- {P}/events",
    f"git -C /x clean -fd {P}",
]

ALLOWED = [
    "git rm -r --cached x",
    f"git rm -r --cached {P}",
    "find . -name '*.pyc'",
    "find . -name '*.pyc' -delete",
    "find build -delete",
    "rm -r -f build",
    "rm -rf build dist",
    "rm -r -f /tmp/x",
    f"rm -r {P}/local/scratch",
    f"rm {P}/local/note.txt",
    f"rm -r {P}/events/../local/scratch",
    f"rm -r {P}/../scratch",
    f"rm -r /tmp/{P}/../scratch",
    f"git clean -nd {P}",
    f"git clean -dn {P}",
    f"git clean --dry-run -fd {P}",
    f"find {P}/local -name '*.tmp' -exec rm {{}} +",
    f"rmdir /tmp/{P}x",
    "rm -f -r node_modules",
    f"echo 'rm -r -f {P}' > notes.txt",
    f"echo mv {P} /tmp/x",
    f"grep -rn 'rm -r -f {P}' docs",
    f"git commit -m 'mv {P} away'",
    f"ls {P}",
    f"cat {P}/events/a.jsonl",
    f"cp {P}/events/a.jsonl /tmp/a.jsonl",
    "mv /tmp/a.txt /tmp/b.txt",
    f"mv {P}x /tmp/x",
    f"mv x.{P} y",
    "truncate -s 0 /tmp/log",
    "unlink /tmp/link",
    "shred -u /tmp/secret",
    "git clean -fdx build",
    "git clean -n",
    f"git status {P}",
    f"git add {P}/events",
]


@pytest.mark.parametrize("cmd", REFUSED)
def test_the_event_log_is_refused_by_its_path(cmd):
    r = _check(cmd)
    assert r is not None, f"allowed: {cmd!r}"
    assert P in r.message() or P in r.instead or P in r.entry


@pytest.mark.parametrize("cmd", ALLOWED)
def test_a_look_alike_is_still_allowed(cmd):
    assert _check(cmd) is None, f"refused: {cmd!r}"


@pytest.mark.parametrize("cmd", [f"mv {P} /tmp/x", f"rm -r -f {P}", f"find {P} -delete"])
def test_the_operator_lifts_it_for_a_session(cmd):
    assert _check(cmd, {"DDFLOW_HOOKS_ALLOW": "all"}) is None


def test_the_path_guard_can_be_lifted_alone():
    assert _check(f"mv {P} /tmp/x", {"DDFLOW_HOOKS_ALLOW": "ddflow-dir"}) is None
    assert _check(f"mv {P} /tmp/x", {"DDFLOW_HOOKS_ALLOW": "pkill"}) is not None
