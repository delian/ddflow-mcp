"""HR-probes-mcp: the MCP-in-a-one-shot probe runs in a container whose network limit is enforced from
OUTSIDE it: an `--internal` docker network (no route to anywhere), a host-side forwarder that carries
bytes to ONE host and port, a non-root user, no added capability, ONE mount, no environment. The
Hermes install and warm-up happen in an image build layer, so the run container never needs PyPI.
Nothing here needs docker or the network: the builders return argv and text, the forwarder is run
against loopback sockets."""

from __future__ import annotations

import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "probes" / "hermes"))
import isolated as ISO
import mcp_probes as MCP

URL = "http://bridge.invalid:18000/v1"


def test_the_network_is_internal_so_the_limit_does_not_depend_on_the_container():
    argv = ISO.network_argv("ddflow-probe-x")
    assert argv[:3] == ["docker", "network", "create"] and "--internal" in argv


def test_the_run_container_has_no_capability_no_root_no_env_and_one_mount(tmp_path):
    argv = ISO.run_argv("c1", tmp_path, image="img:1", network="ddflow-probe-x")
    joined = " ".join(argv)
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert not any(a.startswith("--cap-add") for a in argv) and "--privileged" not in joined
    assert "NET_ADMIN" not in joined
    user = argv[argv.index("--user") + 1]
    assert user.split(":")[0] not in ("0", "root", "")
    assert argv[argv.index("--network") + 1] == "ddflow-probe-x"
    assert not any(a == "-e" or a.startswith(("--env", "-e=", "--env-file")) for a in argv)
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a in ("-v", "--volume", "--mount")]
    assert mounts == [f"{tmp_path}:/probe"] and "no-new-privileges" in joined


def test_the_image_is_built_from_the_install_script_alone_and_runs_as_a_non_root_user():
    text = ISO.dockerfile("caafe5389ae585ef77387a962aee05b1bcf17029")
    assert text.count("COPY ") == 1 and "COPY install.sh" in text
    assert "USER probe" in text and "ENV GEMINI" not in text and "KEY" not in text
    assert "--commit caafe5389ae585ef77387a962aee05b1bcf17029" in text
    assert "hermes chat --oneshot" in text  # the warm-up that needs PyPI is a build layer


def test_the_forwarder_carries_bytes_to_its_one_target_and_nowhere_else():
    echo = socket.socket()
    echo.bind(("127.0.0.1", 0))
    echo.listen(1)
    seen = []

    def serve():
        c, _ = echo.accept()
        seen.append(c.recv(100))
        c.sendall(b"pong")
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    fw = ISO.Forwarder("127.0.0.1", 0, "127.0.0.1", echo.getsockname()[1])
    fw.start()
    try:
        c = socket.create_connection(("127.0.0.1", fw.port), timeout=5)
        c.sendall(b"ping")
        assert c.recv(100) == b"pong" and seen == [b"ping"]
        c.close()
        assert fw.target == ("127.0.0.1", echo.getsockname()[1])  # fixed at construction
    finally:
        fw.stop()
        echo.close()


def test_the_forwarder_refuses_a_target_that_is_not_a_host_and_port():
    with pytest.raises(ValueError):
        ISO.Forwarder("127.0.0.1", 0, "", 80)
    with pytest.raises(ValueError):
        ISO.Forwarder("127.0.0.1", 0, "h", 0)


def test_the_batch_is_a_few_prompts_each_bounded_and_on_the_one_route():
    ps = MCP.build(URL)
    assert 0 < len(ps) <= 8
    for p in ps:
        assert 0 < p.timeout <= MCP.WALL_S, p.id
        if "hermes chat" in p.cmd:
            assert "--max-turns" in p.cmd and "--reasoning high" in p.cmd and URL in p.cmd, p.id
        assert "gemini" not in p.cmd.lower() and "10.220" not in p.cmd, p.id


def test_the_z_probe_runs_before_any_gateway_is_started():
    ids = [p.id for p in MCP.build(URL)]
    z, gw = (next(i for i, n in enumerate(ids) if k in n) for k in ("-z-", "gateway"))
    assert z < gw  # a gateway-free -z measurement, not one confounded by q3's live gateway


def test_the_gateway_check_neither_matches_itself_nor_hides_the_status():
    q3 = next(p for p in MCP.build(URL) if "gateway" in p.id)
    assert "[h]ermes_cli" in q3.cmd and "pgrep -af '[h]ermes_cli.main.*gateway' > " in q3.cmd
    assert "gw-pgrep-rc" in q3.cmd  # the status marker exists...
    assert (
        "| cut" not in q3.cmd.split("gw-pgrep-rc")[0].rsplit("pgrep", 1)[-1]
    )  # ...and is not a pipe's


def test_each_chat_probe_starts_with_an_empty_stub_log():
    for p in MCP.build(URL):
        if "hermes chat" in p.cmd or "hermes -z" in p.cmd:
            assert ": > /probe/stub-mcp-log.jsonl" in p.cmd, p.id
            assert "--stub-log" in p.cmd, p.id  # the stub's own log, not only the model's words


def test_the_connect_timeout_does_not_cut_a_slow_reply_and_a_half_close_keeps_the_reply():
    """The timeout bounds the CONNECT only (a reasoning model may be silent for minutes), and a client
    that half-closes after its request still gets the whole reply."""
    import time

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def slow():
        c, _ = srv.accept()
        got = b""
        while chunk := c.recv(100):
            got += chunk
        time.sleep(0.8)  # longer than the 0.3 s connect timeout below
        c.sendall(b"late:" + got)
        c.close()

    threading.Thread(target=slow, daemon=True).start()
    fw = ISO.Forwarder("127.0.0.1", 0, "127.0.0.1", srv.getsockname()[1], connect_timeout=0.3)
    fw.start()
    try:
        c = socket.create_connection(("127.0.0.1", fw.port), timeout=10)
        c.sendall(b"req")
        c.shutdown(socket.SHUT_WR)  # half-close: the request is complete, the reply is still due
        data = b""
        while chunk := c.recv(100):
            data += chunk
        assert data == b"late:req"
    finally:
        fw.stop()
        srv.close()


def test_the_batch_asks_the_four_questions():
    text = " ".join(p.id for p in MCP.build(URL))
    for needle in ("default", "toolset", "gateway", "-z", "call"):
        assert needle in text, needle


def test_the_runner_refuses_before_touching_docker_without_an_endpoint_or_on_a_version_mismatch(
    monkeypatch, tmp_path, capsys
):
    import run_mcp_probes as RUN

    out = ["--out", str(tmp_path), "--date", "2026-11-25"]
    monkeypatch.delenv("DDFLOW_PROBE_LAN_URL", raising=False)
    assert RUN.main([*out, "--version", RUN.VERSION]) == 2
    monkeypatch.setenv("DDFLOW_PROBE_LAN_URL", "http://bridge.invalid:8000/v1")
    assert RUN.main([*out, "--version", "9.9.9"]) == 2
    assert "mislabel" in capsys.readouterr().err


def test_a_malformed_endpoint_port_is_refused_with_the_message_not_a_traceback(
    monkeypatch, tmp_path, capsys
):
    import run_mcp_probes as RUN

    monkeypatch.setenv("DDFLOW_PROBE_LAN_URL", "http://bridge.invalid:80800/v1")
    assert RUN.main(["--out", str(tmp_path), "--date", "2026-11-25", "--version", RUN.VERSION]) == 2
    assert "DDFLOW_PROBE_LAN_URL" in capsys.readouterr().err
