"""HR-probes: the probe runner reaches the container only through an Exec port and has a fake.

The probes (probes/hermes/) run Hermes inside a disposable container with the operator's consent
(HR-decide, 2026-11-24). What those tests pin is the safety contract of the runner, with no docker:
the container mounts ONE fresh probe directory and nothing else, passes no secret, is removed even
when a probe raises, and a saved fixture never carries a secret value."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "probes" / "hermes"))
import runner as R

#: A placeholder, not a credential (kept low-entropy so a secret scanner does not mistake it for one).
SECRET = "placeholder-value-for-the-test"


def test_the_container_command_mounts_only_the_probe_directory(tmp_path):
    argv = R.container_argv("ddflow-hermes-probe-x", tmp_path, image="ubuntu:22.04")
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a in ("-v", "--volume", "--mount")]
    assert mounts == [f"{tmp_path}:/probe"]
    joined = " ".join(argv).replace(
        str(tmp_path), "<probe-dir>"
    )  # its own path may sit under /home
    for forbidden in (
        "/home",
        "SSH_AUTH_SOCK",
        ".ssh",
        "docker.sock",
        "--privileged",
        "--net=host",
    ):
        assert forbidden not in joined, forbidden
    assert "--cap-drop" in argv and "no-new-privileges" in joined
    assert "-e" not in argv and "--env-file" not in argv  # no secret and no env at all


def test_b5e4c3b1f88_probe_directory_under_home_is_not_a_forbidden_host_path():
    """B5e4c3b1f88: normalize the probe path before checking forbidden hosts."""

    probe_dir = Path("/home/ddflow-hermes-test-probe")
    argv = R.container_argv("ddflow-hermes-probe-x", probe_dir, image="ubuntu:22.04")
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a in ("-v", "--volume", "--mount")]
    joined = " ".join(argv).replace(str(probe_dir), "<probe-dir>")

    assert mounts == [f"{probe_dir}:/probe"]
    assert "/home" not in joined


def test_a_probe_directory_that_is_not_empty_or_is_a_home_is_refused(tmp_path):
    (tmp_path / "x").write_text("y")
    with pytest.raises(R.Refused):
        R.check_probe_dir(tmp_path)
    with pytest.raises(R.Refused):
        R.check_probe_dir(Path.home())
    with pytest.raises(R.Refused):
        R.check_probe_dir(Path(__file__).resolve().parents[1])  # the checkout


def test_the_container_is_removed_even_when_a_probe_raises(tmp_path):
    ex = R.FakeExec(raise_on="boom")
    with pytest.raises(RuntimeError):
        with R.disposable(ex, tmp_path / "probe", name="c1"):
            ex.run(["boom"], timeout=1)
    assert ex.calls[0][:2] == ["docker", "run"] and ex.calls[-1][:3] == ["docker", "rm", "-f"]


def test_a_saved_fixture_is_dated_versioned_and_carries_no_secret(tmp_path):
    res = R.ExecResult(["hermes", "--version"], 0, "Hermes 0.23.3 token " + SECRET, "", 0.5)
    path = R.save(
        tmp_path,
        "p0-version",
        res,
        version="0.23.3",
        date="2026-11-24",
        secrets=[SECRET],
    )
    data = json.loads(path.read_text())
    assert data["version"] == "0.23.3" and data["date"] == "2026-11-24" and data["rc"] == 0
    assert SECRET not in path.read_text() and "[redacted]" in data["stdout"]


def test_a_fake_exec_answers_in_order_and_records_calls():
    ex = R.FakeExec(
        script=[R.ExecResult(["a"], 0, "one", "", 0.0), R.ExecResult(["b"], 2, "", "bad", 0.0)]
    )
    assert ex.run(["a"], timeout=1).stdout == "one"
    assert ex.run(["b"], timeout=1).rc == 2
    assert list(ex.calls) == [["a"], ["b"]]
