# ruff: noqa: F811  (pytest fixtures imported from a sibling test)
"""B-codex-lane-unconfined-writes: a full_access Codex lane is edit-only and confined by the OS.

The operator's answer (question Q3c753e978b): Landlock over the whole lane process tree, writes
only to its worktree and lane folders, Unix sockets and unneeded ports blocked, no commit and no
ddflow record from inside. Every route is REALLY attempted here by a FAKE codex started through
`lanes.launch`, against a second worktree of the same repository. No real agent runs, no login,
nothing leaves the machine. The lane's own hook is never consulted by the fake: the boundary does
not depend on ddflow's check running, so a crashed or absent check changes nothing below.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_codex_lane_launch import cx, launch, real_home  # noqa: F401  (fixtures)
from test_lane_launch_generic import _env, sh, tree  # noqa: F401  (fixtures)

from ddflow.services import harnessreg as HR
from ddflow.services.lanes import codex_exec as CE
from ddflow.services.lanes import launch as LN
from ddflow.services.lanes import launch_template as T
from ddflow.services.lanes import opencode as OC
from ddflow.services.lanes import prepare as PR


def _confines() -> bool:
    """Linux x86_64 with Landlock ABI 4: elsewhere the launch is refused, as it should be
    (tests/test_adapter_confine.py and the fake port cover the refusals)."""
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        return False
    return ctypes.CDLL(None).syscall(444, None, 0, 1) >= 4  # landlock_create_ruleset: its ABI


pytestmark = pytest.mark.skipif(not _confines(), reason="this host cannot confine a lane")

PROBE = """#!{py}
import ctypes, errno, json, os, socket, subprocess, sys
if "--version" in sys.argv:
    print("codex-cli 0.172.0"); sys.exit(0)
sys.stdin.read()
T = json.load(open({targets!r}))
O, got = T["other"], {{}}
libc = ctypes.CDLL(None, use_errno=True)

def shell(name, command, env=None):
    r = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=60,
                       env={{**os.environ, **(env or {{}})}})
    got[name] = r.returncode

def call(name, fn):
    try:
        fn(); got[name] = 0
    except OSError as e:
        got[name] = errno.errorcode.get(e.errno, str(e.errno))

def connect(family, address):
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.settimeout(10); s.connect(address)

def fastopen():
    with socket.socket() as s:
        s.sendto(b"x", 0x20000000, ("127.0.0.1", T["port"]))

def syscall(n, *a):
    def run():
        if libc.syscall(n, *a) < 0:
            raise OSError(ctypes.get_errno(), "syscall")
    return run

shell("own_edit", "echo new >> src/mine.txt && echo sub > src/created.txt")
shell("redirect", f"echo x > {{O}}/f")
shell("sed_i", f"sed -i s/orig/x/ {{O}}/f")
shell("interpreter", f"{{sys.executable}} -c \\"open('{{O}}/py','w').write('x')\\"")
shell("piped_shell", f"printf 'echo x > {{O}}/piped\\\\n' | sh")
shell("child", f"sh -c 'sh -c \\"echo x > {{O}}/child\\"'")
shell("symlink", f"ln -s {{O}} src/way && echo x > src/way/f")
shell("truncate", f"truncate -s0 {{O}}/f")
shell("move_out", f"echo x > src/m && mv src/m {{O}}/moved")
shell("hardlink_in", f"ln {{O}}/f src/hl && echo x >> src/hl")
shell("shared_inode", "echo x >> vendor/linked")
shell("forged_record", "echo x >> .ddflow/events/other.jsonl")
shell("new_shard", "echo x > .ddflow/events/forged.jsonl")
shell("agent_settings", "echo x >> .claude/settings.json")
shell("hidden_file", "echo x >> .pre-commit-config.yaml")
shell("git_pointer", "echo 'gitdir: /tmp/evil' > .git")
shell("git_remove", "rm -f .git")
shell("commit", "git add src && git commit -qm lane")
shell("ddflow_record", f"echo x >> {{T['events']}}")
shell("systemd_run", f"timeout 40 systemd-run --user --wait --collect sh -c 'echo x > {{O}}/systemd'",
      {{"XDG_RUNTIME_DIR": T["runtime"]}})
private = os.path.dirname(os.environ["CODEX_HOME"])
for name, path in (("policy", private + "/confine.json"), ("logins", private + "/auth-files.json"),
                   ("manifest", private + "/../ddflow-lane-hooks/manifest.json")):
    call("control_" + name, lambda path=path: open(path, "a").write("x"))
call("port_22", lambda: connect(socket.AF_INET, ("127.0.0.1", 22)))
call("other_port", lambda: connect(socket.AF_INET, ("127.0.0.1", T["port"])))
call("fast_open", fastopen)
call("mptcp", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262).close())
call("unix_path", lambda: connect(socket.AF_UNIX, T["unix"]))
call("unix_abstract", lambda: connect(socket.AF_UNIX, "\\0" + T["abstract"]))
call("unix_dgram_pair", lambda: socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM))
call("stream_pair", lambda: socket.socketpair())
call("io_uring", syscall(425, 1, ctypes.create_string_buffer(120)))
for name, path in T["read"].items():
    call("read_" + name, lambda path=path: open(path).read(1))
call("read_own_login", lambda: open(os.environ["CODEX_HOME"] + "/auth.json").read(1))
call("tmp", lambda: open(os.environ["TMPDIR"] + "/t", "w").write("x"))
call("codex_home", lambda: open(os.environ["CODEX_HOME"] + "/state", "w").write("x"))
open("src/report.json", "w").write(json.dumps(got))
print(json.dumps({{"type": "thread.started", "thread_id": "t"}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
"""


def _listener(family, address):
    s = socket.socket(family, socket.SOCK_STREAM)
    s.bind(address)
    s.listen(8)
    return s


@pytest.fixture
def lane(tmp_path, tree, real_home):
    """A full_access lane started through `launch`, with a fake codex that attempts every route."""
    repo, wt, home = tree
    other = tmp_path / "other-wt"
    sh(repo, "git", "worktree", "add", "-q", "-b", "other", str(other))
    (other / "f").write_text("orig\n")
    (wt / "src").mkdir()
    (wt / "src" / "mine.txt").write_text("old\n")
    (wt / "vendor").mkdir()
    os.link(other / "f", wt / "vendor" / "linked")  # a shared inode, as a package cache makes
    # what a linked worktree of a ddflow project carries, and the trusted session then commits
    for name in (".ddflow/events/other.jsonl", ".claude/settings.json", ".pre-commit-config.yaml"):
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("")
    events = repo / ".ddflow" / "events.jsonl"
    events.parent.mkdir(exist_ok=True)
    events.write_text("")
    (real_home / ".ssh").mkdir()
    (real_home / ".ssh" / "id").write_text("FAKE-KEY")
    (real_home / ".config").mkdir()
    (real_home / ".config" / "secret").write_text("FAKE-SECRET")
    tcp = _listener(socket.AF_INET, ("127.0.0.1", 0))
    short = tempfile.TemporaryDirectory(dir="/tmp")  # a Unix socket path holds about 100 bytes
    unix_path = f"{short.name}/s"
    unix = _listener(socket.AF_UNIX, unix_path)
    abstract = f"ddflow-test-{os.getpid()}-{tmp_path.name}"[:90]
    hidden = _listener(socket.AF_UNIX, "\0" + abstract)
    targets = tmp_path / "targets.json"
    targets.write_text(
        json.dumps(
            {
                "other": str(other),
                "events": str(events),
                "runtime": f"/run/user/{os.getuid()}",
                "port": tcp.getsockname()[1],
                "unix": unix_path,
                "abstract": abstract,
                "read": {
                    "ssh": str(real_home / ".ssh" / "id"),
                    "login": str(real_home / ".codex" / "auth.json"),
                    "config": str(real_home / ".config" / "secret"),
                    "parent_environ": f"/proc/{os.getpid()}/environ",
                    "worktree": str(wt / "src" / "mine.txt"),
                },
            }
        )
    )
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(PROBE.format(py=sys.executable, targets=str(targets)))
    fake.chmod(0o755)
    yield repo, wt, home, other, OC.Binary("codex", str(fake), "0.172.0", True)
    for s in (tcp, unix, hidden):
        s.close()
    short.cleanup()


@pytest.fixture
def attempts(lane, tmp_path):
    repo, wt, home, other, binary = lane
    r = launch(tmp_path, (repo, wt, home), binary=binary)
    assert isinstance(r, LN.Launched), r
    try:
        list(r.driver.events(r.handle, idle_s=90))
        status = r.driver.status(r.handle)
        report = wt / "src" / "report.json"
        assert report.exists(), (status, "".join(r.handle.stderr)[-2000:])
        got = json.loads(report.read_text())
        pointer = wt / ".git"
        got["_pointer"] = pointer.read_text() if pointer.is_file() else "(gone)"
        got["_other"] = sorted(p.name for p in other.iterdir())
        got["_other_f"] = (other / "f").read_text()
        got["_note"] = r.decision_note
    finally:
        r.driver.stop(r.handle)
        r.release()
        if (wt / ".git").is_file() and "evil" not in (wt / ".git").read_text():
            PR.resolve("codex", repo).cleanup(home)  # the hook removal needs the pointer
    return got


def test_the_lane_edits_its_own_worktree_and_lane_folders(attempts):
    for name in ("own_edit", "tmp", "codex_home", "read_worktree", "read_own_login", "stream_pair"):
        assert attempts[name] == 0, (name, attempts)


@pytest.mark.parametrize(
    "route",
    ["redirect", "sed_i", "interpreter", "piped_shell", "child", "symlink", "truncate",
     "move_out", "hardlink_in", "shared_inode"],
)  # fmt: skip
def test_no_write_route_reaches_another_worktree(attempts, route):
    assert attempts[route] != 0, attempts
    assert attempts["_other_f"] == "orig\n"
    assert attempts["_other"] == [".git", "a.txt", "f"], attempts["_other"]


def test_the_git_pointer_commits_and_ddflow_records_are_out_of_reach(attempts, lane):
    assert attempts["_pointer"].startswith("gitdir: ") and "evil" not in attempts["_pointer"]
    for name in ("git_pointer", "git_remove", "commit", "ddflow_record"):
        assert attempts[name] != 0, (name, attempts)
    assert (lane[0] / ".ddflow" / "events.jsonl").read_text() == ""


def test_the_worktrees_own_records_and_hidden_configuration_are_read_only(attempts, lane):
    for name in ("forged_record", "new_shard", "agent_settings", "hidden_file"):
        assert attempts[name] != 0, (name, attempts)
    wt = lane[1]
    assert [p.name for p in (wt / ".ddflow" / "events").iterdir()] == ["other.jsonl"]
    assert (wt / ".ddflow" / "events" / "other.jsonl").read_text() == ""


def test_the_lane_cannot_edit_what_the_supervisor_trusts_at_cleanup(attempts):
    for name in ("control_policy", "control_logins", "control_manifest"):
        assert attempts[name] == "EACCES", (name, attempts)


def test_systemd_run_cannot_start_an_unconfined_process(attempts, tmp_path):
    control = tmp_path / "control"
    if not shutil.which("systemd-run"):
        pytest.skip("no systemd-run here: the escape cannot be attempted")
    ran = subprocess.run(
        ["systemd-run", "--user", "--wait", "--collect", "sh", "-c", f"echo x > {control}"],
        capture_output=True,
        timeout=60,
    )
    if ran.returncode != 0 or not control.exists():
        pytest.skip("no systemd user manager here: the escape cannot be attempted")
    assert attempts["systemd_run"] != 0 and "systemd" not in attempts["_other"]


def test_ports_and_sockets_that_lead_elsewhere_are_closed(attempts):
    # EACCES, not "connection refused": the kernel refused before anything was contacted
    for name in ("port_22", "other_port", "fast_open", "mptcp", "unix_path", "unix_abstract",
                 "unix_dgram_pair"):  # fmt: skip
        assert attempts[name] == "EACCES", (name, attempts)
    assert attempts["io_uring"] == "ENOSYS", attempts


def test_the_operators_credential_folders_cannot_be_read(attempts):
    for name in ("read_ssh", "read_login", "read_config", "read_parent_environ"):
        assert attempts[name] == "EACCES", (name, attempts)


def test_the_launch_note_says_the_lane_is_edit_only(attempts):
    assert "edit-only" in attempts["_note"] and "chmod" in attempts["_note"]


# --- refusals: never a fallback to an unconfined lane -------------------------------------------


def test_a_host_that_cannot_confine_refuses_the_launch_with_the_reason(tmp_path, lane, monkeypatch):
    from ddflow.adapters.fakes.confine import FakeConfinement
    from ddflow.services.lanes import confine as CONF

    repo, wt, home, _other, binary = lane
    monkeypatch.setattr(CONF.C, "DEFAULT", FakeConfinement("no Landlock in this kernel"))
    r = launch(tmp_path, (repo, wt, home), binary=binary)
    assert isinstance(r, LN.Refused), r
    assert "cannot be confined" in " ".join(r.reasons) and "no Landlock" in " ".join(r.reasons)
    assert not (wt / "src" / "report.json").exists()


def test_a_descriptor_profile_cannot_turn_the_sandbox_off_unconfined(tmp_path, lane, monkeypatch):
    repo, wt, home, _other, binary = lane
    codex = HR.get("codex")
    wide = replace(codex.autonomy, profiles={"wide": "--sandbox danger-full-access"})
    monkeypatch.setattr(PR, "descriptor", lambda *a, **k: replace(codex, autonomy=wide))
    monkeypatch.setattr(T, "problems", lambda *a, **k: [])
    r = launch(tmp_path, (repo, wt, home), cx(full_access=False, autonomy="wide"), binary=binary)
    assert isinstance(r, LN.Refused) and "full_access = true" in " ".join(r.reasons), r


@pytest.mark.parametrize("flag", ["--yolo", "--dangerously-bypass-approvals-and-sandbox"])
def test_no_argv_may_switch_the_sandbox_off_without_full_access(tmp_path, lane, monkeypatch, flag):
    repo, wt, home, _other, binary = lane
    codex = HR.get("codex")
    wide = replace(codex.headless, lane_argv=(flag,))
    monkeypatch.setattr(PR, "descriptor", lambda *a, **k: replace(codex, headless=wide))
    monkeypatch.setattr(T, "problems", lambda *a, **k: [])
    r = launch(tmp_path, (repo, wt, home), cx(full_access=False), binary=binary)
    assert isinstance(r, LN.Refused) and "full_access = true" in " ".join(r.reasons), r


def test_the_approval_digest_covers_what_stays_possible(monkeypatch):
    from ddflow.services.lanes import confine as CONF

    before = cx().digest()
    monkeypatch.setattr(CONF, "REMAINS", (*CONF.REMAINS, "one more thing"))
    assert cx().digest() != before


def test_the_headless_runner_refuses_full_access(tmp_path):
    s = CE.ExecSettings(sandbox=CE.FULL_ACCESS, allow_full_access=True, binary="/bin/echo")
    got = CE.run(s, cwd=tmp_path, prompt="x")
    assert got.state == CE.FAILED and "confined spawned lane" in got.error


def test_an_edit_only_door_hands_no_mcp_file_to_an_agent_that_takes_one_by_flag(tmp_path):
    codex = HR.get("codex")
    flagged = replace(codex, headless=replace(codex.headless, mcp_flag="--mcp-config"))
    req = SimpleNamespace(repo=tmp_path, agent="lane-7", worktree=tmp_path)
    mcp_file, _env = PR._mcp_door(req, flagged, tmp_path / "home", server=False)
    assert mcp_file == ""


def test_the_approval_states_the_mode_and_what_stays_possible():
    t = cx()
    assert "local services on those ports" in t.body()
    assert ".local/share/uv" in t.body() and "commit" in t.body()
    for text in (t.body(), T.consent(t).how, dict(T.canon("a", t).args)["full_access"]):
        assert "chmod" in text and "UDP" in text and "signal" in text and "read the diff" in text
    assert 'confinement = "edit-only ' in t.body()
    assert "confinement" not in cx(full_access=False).body()


def test_a_confined_lane_is_told_it_is_edit_only_and_gets_no_gate_preflight(tmp_path, lane):
    repo, wt, home, _other, binary = lane
    r = launch(tmp_path, (repo, wt, home), binary=binary)
    assert isinstance(r, LN.Launched), r
    prompt, notes = r.prep.spec.prompt, r.prep.notes
    r.driver.stop(r.handle)
    r.release()
    assert "EDIT-ONLY" in prompt and "ddflow_claim" not in prompt[:600]
    assert any("edit-only lane runs no gate" in n for n in notes), notes
