"""The `Confinement` port: the default adapter and the fake (CONFORMANCE), and the refusals of
``adapters/confine_exec``: whenever it cannot confine, the command is NOT run."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ddflow.adapters import confine as C
from ddflow.adapters import confine_exec as X
from ddflow.adapters.confine import Confinement, Policy
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.confine import FakeConfinement

linux = pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine != "x86_64" or X.abi() < X.MIN_ABI,
    reason="confinement needs Linux x86_64 with Landlock",
)


def confinement_conformance(t: Confinement) -> None:
    argv = t.wrap(Path("/p/policy.json"), ("agent", "--flag"))
    assert argv[-3:] == ("--", "agent", "--flag") and "/p/policy.json" in argv
    assert isinstance(t.problem(Path("/nonexistent/policy.json")), str)


CONFORMANCE = {
    "Confinement": {
        "real": lambda monkeypatch: C.LandlockConfinement(),
        "fake": lambda cls: cls(),
        "cases": confinement_conformance,
    }
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert isinstance(C.LandlockConfinement(), Confinement)
    assert FAKES["Confinement"] is FakeConfinement


def _policy(tmp_path: Path, **kw) -> Path:
    (tmp_path / "own").mkdir(exist_ok=True)
    base = {"write": (str(tmp_path / "own"),), "canary": str(tmp_path / "canary")}
    file = tmp_path / "policy.json"
    file.write_text(json.dumps(Policy(**{**base, **kw}).data()))
    return file


def _run(tmp_path: Path, file: Path, code: str, **kw):
    argv = C.DEFAULT.wrap(file, (sys.executable, "-I", "-S", "-c", code))
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, **kw)


@linux
def test_a_policy_that_applies_has_no_problem_and_leaves_no_canary(tmp_path):
    assert C.DEFAULT.problem(_policy(tmp_path)) == ""
    assert not (tmp_path / "canary").exists()


@linux
@pytest.mark.parametrize(
    "broken",
    [
        {"write": ("/proc/self/no-such-folder",)},
        {"write_except": (("/proc/self/no-such-folder", ()),)},
        {"ports": (10**9,)},
    ],
)
def test_a_policy_that_cannot_apply_runs_nothing(tmp_path, broken):
    file = _policy(tmp_path, **broken)
    got = _run(tmp_path, file, "print('RAN')")
    assert got.returncode != 0 and "RAN" not in got.stdout and "nothing was run" in got.stderr
    assert C.DEFAULT.problem(file)


@linux
def test_a_canary_that_can_still_be_written_runs_nothing(tmp_path):
    file = _policy(tmp_path, canary=str(tmp_path / "own" / "canary"))  # inside a write folder
    got = _run(tmp_path, file, "print('RAN')")
    assert got.returncode == X.NOT_RUN and "RAN" not in got.stdout
    assert "still be written" in got.stderr


@linux
def test_a_missing_or_corrupt_policy_runs_nothing(tmp_path):
    for text in (None, "{not json", "{}"):
        file = tmp_path / "p.json"
        if text is not None:
            file.write_text(text)
        got = _run(tmp_path, file, "print('RAN')")
        assert got.returncode == X.NOT_RUN and "RAN" not in got.stdout, text


@linux
def test_an_old_kernel_is_refused_with_the_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(X, "abi", lambda: 3)
    monkeypatch.setattr(X, "_close_inherited", lambda: None)  # in this process: close nothing
    with pytest.raises(X.Refused, match="ABI is 3"):
        X.apply(json.loads(_policy(tmp_path).read_text()))


@linux
def test_an_inherited_descriptor_is_closed(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("orig")
    fd = os.open(victim, os.O_WRONLY | os.O_APPEND)
    try:
        os.set_inheritable(fd, True)
        got = _run(tmp_path, _policy(tmp_path), f"import os; os.write({fd}, b'x')", pass_fds=(fd,))
    finally:
        os.close(fd)
    assert got.returncode != 0 and "Bad file descriptor" in got.stderr
    assert victim.read_text() == "orig"


@linux
def test_a_socket_or_a_file_as_standard_input_or_output_is_refused(tmp_path):
    file = _policy(tmp_path)
    a, b = socket.socketpair()
    with a, b:
        argv = C.DEFAULT.wrap(file, ("/bin/echo", "RAN"))
        got = subprocess.run(argv, stdin=a.fileno(), capture_output=True, text=True, timeout=60)
    assert got.returncode == X.NOT_RUN and "socket" in got.stderr
    with open(tmp_path / "out", "w") as out:
        got = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, text=True, timeout=60)
    assert got.returncode == X.NOT_RUN and (tmp_path / "out").read_text() == ""


@linux
def test_a_canary_that_fails_for_another_reason_is_no_proof(tmp_path):
    file = _policy(tmp_path, canary=str(tmp_path / "no-such-folder" / "canary"))
    got = _run(tmp_path, file, "print('RAN')")
    assert got.returncode == X.NOT_RUN and "RAN" not in got.stdout


@linux
def test_a_writable_device_as_standard_output_is_refused(tmp_path):
    argv = C.DEFAULT.wrap(_policy(tmp_path), ("/bin/echo", "RAN"))
    with open("/dev/zero", "w") as out:
        got = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, text=True, timeout=60)
    assert got.returncode == X.NOT_RUN and "descriptor 1" in got.stderr


@linux
def test_existing_system_v_objects_cannot_be_used(tmp_path):
    code = (
        "import ctypes, errno\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "for nr in (30, 31, 65, 66, 69, 70, 71, 220):\n"
        "    ctypes.set_errno(0)\n"
        "    libc.syscall(nr, -1, 0, 0, 0)\n"
        "    print(nr, errno.errorcode.get(ctypes.get_errno()))\n"
    )
    got = _run(tmp_path, _policy(tmp_path), code)
    assert got.returncode == 0, got.stderr
    assert [line.split()[1] for line in got.stdout.splitlines()] == ["EACCES"] * 8, got.stdout


@linux
def test_a_denied_symlink_hides_its_target_too(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "key").write_text("FAKE")
    link = tmp_path / "home" / ".aws"
    link.parent.mkdir()
    link.symlink_to(vault)
    file = _policy(tmp_path, deny=(str(link),))
    got = _run(tmp_path, file, f"open({str(vault / 'key')!r}).read()")
    assert got.returncode != 0 and "PermissionError" in got.stderr


@linux
def test_an_allowed_port_connects_and_another_does_not(tmp_path):
    with socket.socket() as a, socket.socket() as b:
        for s in (a, b):
            s.bind(("127.0.0.1", 0))
            s.listen(2)
        ok, no = a.getsockname()[1], b.getsockname()[1]
        code = (
            "import socket\n"
            f"socket.create_connection(('127.0.0.1', {ok}), 5).close(); print('OK')\n"
            f"socket.create_connection(('127.0.0.1', {no}), 5)\n"
        )
        got = _run(tmp_path, _policy(tmp_path, ports=(ok,)), code)
    assert got.stdout == "OK\n" and "PermissionError" in got.stderr, got.stderr


@linux
def test_standard_input_must_be_a_pipe_or_null_even_for_reading(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("FAKE")
    argv = C.DEFAULT.wrap(_policy(tmp_path, deny=(str(secret),)), ("/bin/cat",))
    with open(secret) as handle:
        got = subprocess.run(argv, stdin=handle, capture_output=True, text=True, timeout=60)
    assert got.returncode == X.NOT_RUN and "FAKE" not in got.stdout


@linux
def test_no_other_route_to_sockets_or_processes_is_left(tmp_path):
    with tempfile.TemporaryDirectory(dir="/tmp") as short, socket.socket(socket.AF_UNIX) as server:
        target = Path(short) / "u"  # a Unix socket path holds about 100 bytes
        server.bind(str(target))
        server.listen(1)
        code = (
            "import ctypes, errno, os, socket\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "def call(*a):\n"
            "    ctypes.set_errno(0)\n"
            "    libc.syscall(*a)\n"
            "    print(errno.errorcode.get(ctypes.get_errno()))\n"
            "call(426, -1, 0, 0, 0, 0, 0)\n"
            "call(427, -1, 0, 0, 0)\n"
            "call(101, 16, os.getppid(), 0, 0)\n"
            "call(310, os.getppid(), 0, 0, 0, 0, 0)\n"
            "call(311, os.getppid(), 0, 0, 0, 0, 0)\n"
            "a, b = socket.socketpair()\n"
            "try:\n"
            f"    a.connect({str(target)!r})\n"
            "except OSError as e:\n"
            "    print(errno.errorcode[e.errno])\n"
        )
        got = _run(tmp_path, _policy(tmp_path), code)
    assert got.stdout.split() == ["ENOSYS", "ENOSYS", "EACCES", "EACCES", "EACCES", "EISCONN"], (
        got.stdout,
        got.stderr,
    )


@linux
def test_a_descriptor_above_a_lowered_limit_is_closed_too(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("orig")
    argv = C.DEFAULT.wrap(_policy(tmp_path), (sys.executable, "-I", "-c",
                                              "import os; os.write(200, b'x')"))  # fmt: skip
    lower = (
        "import os, resource, sys\n"
        f"fd = os.open({str(victim)!r}, os.O_WRONLY | os.O_APPEND)\n"
        "os.dup2(fd, 200); os.close(fd)\n"
        "resource.setrlimit(resource.RLIMIT_NOFILE, (64, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))\n"
        "os.execv(sys.argv[1], sys.argv[1:])\n"
    )
    got = subprocess.run([sys.executable, "-c", lower, *argv], capture_output=True, text=True,
                         timeout=60, stdin=subprocess.DEVNULL)  # fmt: skip
    assert "Bad file descriptor" in got.stderr and victim.read_text() == "orig", got.stderr


@linux
def test_fast_open_connect_and_queue_removal_are_refused(tmp_path):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        code = (
            "import ctypes, errno, socket\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "libc.syscall(241, b'/ddflow-no-such-queue')\n"
            "print(errno.errorcode[ctypes.get_errno()])\n"
            "s = socket.socket()\n"
            "try:\n"
            "    s.setsockopt(socket.IPPROTO_TCP, 30, 1)  # TCP_FASTOPEN_CONNECT\n"
            "except OSError as e:\n"
            "    print(errno.errorcode[e.errno])\n"
            "try:\n"
            f"    s.sendto(b'x', ('127.0.0.1', {server.getsockname()[1]})); print('SENT')\n"
            "except OSError as e:\n"
            "    print('NOT-SENT')\n"
            "s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1); print('OPTION')\n"
        )
        got = _run(tmp_path, _policy(tmp_path), code)
    assert got.stdout.split() == ["EACCES", "EACCES", "NOT-SENT", "OPTION"], (
        got.stdout,
        got.stderr,
    )


@linux
def test_another_processs_environment_is_closed_by_the_confinement_not_the_host(tmp_path):
    read = "import os; open(f'/proc/{os.getppid()}/environ', 'rb').read(1); print('READ')"
    control = subprocess.run(
        [sys.executable, "-c", read], capture_output=True, text=True, timeout=60
    )
    assert control.stdout == "READ\n", control.stderr  # the host alone lets a child read it
    for name in ("environ", "mem"):  # both are opened through the kernel's ptrace access check
        got = _run(tmp_path, _policy(tmp_path), read.replace("environ", name))
        assert got.stdout == "" and "PermissionError" in got.stderr, (name, got.stderr)


@linux
def test_an_existing_canary_is_neither_proof_nor_touched(tmp_path):
    (tmp_path / "own").mkdir()
    canary = tmp_path / "own" / "canary"
    canary.write_text("mine")
    got = _run(tmp_path, _policy(tmp_path, canary=str(canary)), "print('RAN')")
    assert got.returncode == X.NOT_RUN and "RAN" not in got.stdout
    assert canary.read_text() == "mine"


@linux
def test_hidden_entries_made_after_the_policy_are_still_protected(tmp_path):
    home, tree = tmp_path / "home", tmp_path / "tree"
    home.mkdir()
    tree.mkdir()
    (tree / "plain").write_text("")
    file = _policy(tmp_path, deny_hidden=(str(home),), write_except=((str(tree), ()),))
    (home / ".newservice").write_text("FAKE")  # both appear after the policy is written
    (tree / ".claude").mkdir()
    code = (
        f"open({str(tree / 'plain')!r}, 'a').write('x'); print('OK')\n"
        "for path, mode in ((%r, 'r'), (%r, 'a')):\n"
        "    try:\n"
        "        open(path, mode); print('OPENED', path)\n"
        "    except PermissionError:\n"
        "        print('REFUSED')\n"
    ) % (str(home / ".newservice"), str(tree / ".claude" / "settings.json"))
    got = _run(tmp_path, file, code)
    assert got.stdout.split() == ["OK", "REFUSED", "REFUSED"], (got.stdout, got.stderr)


@linux
def test_no_socket_can_be_made_to_listen(tmp_path):
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "try:\n"
        "    s.listen(1); print('LISTENING', s.getsockname())\n"
        "except PermissionError:\n"
        "    print('REFUSED')\n"
    )
    got = _run(tmp_path, _policy(tmp_path), code)
    assert got.stdout.split() == ["REFUSED"], (got.stdout, got.stderr)
