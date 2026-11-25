"""Run the MCP probes (HR-probes-mcp). An operator-run script in `probes/`, outside the ddflow package and
its layering rules (nothing in ddflow imports it); the docker boundary is `runner.Exec`, its sockets `isolated.py`.

Run the MCP probes: build the image, make an internal network, forward ONE host and port to
the container, run the batch as a non-root user, save dated fixtures, then remove every artifact.

    DDFLOW_PROBE_LAN_URL=http://HOST:PORT/v1 python probes/hermes/run_mcp_probes.py --out DIR --version 0.23.3 --date 2026-11-25
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolated as ISO
import mcp_probes as MCP
import runner as R

VERSION = "0.23.3"
COMMIT = "caafe5389ae585ef77387a962aee05b1bcf17029"  # the v0.23.3 tag
INSTALL_URL = "https://hermes-agent.nousresearch.com/install.sh"
INSTALL_SHA256 = "c73dad4dcf7c9ecadb98578e28cc763d23d7be3fa1b513545319038795493214"


def sh(*argv: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, check=False, **kw)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--date", required=True)
    a = ap.parse_args(argv)
    real = os.environ.get("DDFLOW_PROBE_LAN_URL", "")
    parts = urllib.parse.urlparse(real)
    if not (parts.hostname and parts.port):
        sys.stderr.write("set DDFLOW_PROBE_LAN_URL to http://HOST:PORT/v1 (never committed)\n")
        return 2
    if a.version != VERSION:
        sys.stderr.write(
            f"this runner installs Hermes {VERSION}; --version {a.version} would mislabel the fixtures\n"
        )
        return 2
    tag, net, name = (
        "ddflow-hermes-probe-mcp:tmp",
        "ddflow-probe-int-mcp",
        "ddflow-hermes-probe-mcp",
    )
    ctx = Path(tempfile.mkdtemp(prefix="hprobe-ctx-"))
    pdir = Path(tempfile.mkdtemp(prefix="hprobe-dir-"))
    pdir.chmod(0o777)  # the container user is not the host user; the directory is empty and ours
    fw = None
    made = {"net": False, "ctr": False, "img": False}
    try:
        script = ctx / "install.sh"
        dl = sh(
            "curl",
            "-sS",
            "--fail",
            "--location",
            "--max-time",
            "120",
            "-o",
            str(script),
            INSTALL_URL,
        )
        if dl.returncode:
            sys.stderr.write(f"download failed: {dl.stderr[-200:]}\n")
            return 1
        import hashlib

        if hashlib.sha256(script.read_bytes()).hexdigest() != INSTALL_SHA256:
            sys.stderr.write("install script digest changed: stopping\n")
            return 2
        (ctx / "Dockerfile").write_text(ISO.dockerfile(COMMIT))
        b = sh("docker", "build", "-q", "-t", tag, str(ctx))
        made["img"] = b.returncode == 0
        if b.returncode:
            sys.stderr.write(f"image build failed: {b.stderr[-400:]}\n")
            return 1
        sh(*ISO.network_argv(net))
        gw = sh(
            "docker", "network", "inspect", net, "--format", "{{(index .IPAM.Config 0).Gateway}}"
        ).stdout.strip()
        fw = ISO.Forwarder(gw, 0, parts.hostname, parts.port)
        fw.start()
        url = f"http://{gw}:{fw.port}/v1"
        started = sh(*ISO.run_argv(name, pdir, image=tag, network=net))
        made["ctr"] = started.returncode == 0
        if started.returncode:
            sys.stderr.write(f"container start failed: {started.stderr[-200:]}\n")
            return 1
        ex = R.DockerExec(name)
        secrets = (parts.hostname, gw)
        bad = 0
        for p in MCP.build(url):
            res = ex.run(["bash", "-lc", p.cmd], timeout=p.timeout)
            R.save(Path(a.out), p.id, res, version=a.version, date=a.date, secrets=secrets)
            print(f"{p.id}: rc={res.rc} {res.secs:.1f}s")
            bad += (
                1 if res.rc != 0 else 0
            )  # the commands print their own rc: a non-zero one is the docker exec failing
        return 0 if not bad else 1
    finally:
        if fw:
            fw.stop()
        if made["ctr"]:
            sh("docker", "rm", "-f", name)
        if made["net"]:
            for _ in range(
                10
            ):  # the container may still be stopping: the network is busy until it is gone
                if sh("docker", "network", "rm", net).returncode == 0:
                    break
                time.sleep(3)
        if made["img"]:
            sh("docker", "rmi", "-f", tag)
        # the probe directory may hold files of the container user: remove them from inside a throwaway one
        sh(
            "docker",
            "run",
            "--rm",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "DAC_OVERRIDE",
            "--cap-add",
            "FOWNER",
            "-v",
            f"{pdir}:/probe",
            "ubuntu:22.04",
            "bash",
            "-c",
            "rm -rf /probe/* /probe/.[!.]* 2>/dev/null",
        )
        for d in (pdir, ctx):
            subprocess.run(["rm", "-rf", str(d)], check=False)


if __name__ == "__main__":
    sys.exit(main())
