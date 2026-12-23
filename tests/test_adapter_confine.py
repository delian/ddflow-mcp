"""The `Confinement` port: the default adapter and the fake (CONFORMANCE), and the refusals of
``adapters/confine_exec``: whenever it cannot confine, the command is NOT run."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.adapters import confine as C
from ddflow.adapters import confine_exec as X
from ddflow.adapters.confine import Confinement, Policy
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.confine import FakeConfinement

linux = pytest.mark.skipif(sys.platform != "linux" or X.abi() < X.MIN_ABI, reason="no Landlock")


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
        {"write": ("/nonexistent-folder",)},
        {"write_except": (("/nonexistent-folder", ()),)},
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
    assert got.returncode == X.REFUSED and "RAN" not in got.stdout
    assert "still be written" in got.stderr


@linux
def test_a_missing_or_corrupt_policy_runs_nothing(tmp_path):
    for text in (None, "{not json", "{}"):
        file = tmp_path / "p.json"
        if text is not None:
            file.write_text(text)
        got = _run(tmp_path, file, "print('RAN')")
        assert got.returncode == X.REFUSED and "RAN" not in got.stdout, text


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
def test_a_socket_or_a_writable_file_as_standard_input_or_output_is_refused(tmp_path):
    file = _policy(tmp_path)
    a, b = socket.socketpair()
    with a, b:
        argv = C.DEFAULT.wrap(file, ("/bin/echo", "RAN"))
        got = subprocess.run(argv, stdin=a.fileno(), capture_output=True, text=True, timeout=60)
    assert got.returncode == X.REFUSED and "socket" in got.stderr
    with open(tmp_path / "out", "w") as out:
        got = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, text=True, timeout=60)
    assert got.returncode == X.REFUSED and (tmp_path / "out").read_text() == ""


@linux
def test_a_canary_that_fails_for_another_reason_is_no_proof(tmp_path):
    file = _policy(tmp_path, canary=str(tmp_path / "no-such-folder" / "canary"))
    got = _run(tmp_path, file, "print('RAN')")
    assert got.returncode == X.REFUSED and "RAN" not in got.stdout


@linux
def test_a_writable_device_as_standard_output_is_refused(tmp_path):
    argv = C.DEFAULT.wrap(_policy(tmp_path), ("/bin/echo", "RAN"))
    with open("/dev/zero", "w") as out:
        got = subprocess.run(argv, stdout=out, stderr=subprocess.PIPE, text=True, timeout=60)
    assert got.returncode == X.REFUSED and "descriptor 1" in got.stderr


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
