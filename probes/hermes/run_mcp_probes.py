"""Run the MCP probes (HR-probes-mcp). An operator-run script in `probes/`, outside the ddflow package and
its layering rules (nothing in ddflow imports it); the docker boundary is `runner.Exec`, its sockets `isolated.py`.

Run the MCP probes: build the image, make an internal network, forward ONE host and port to
the container, run the batch as a non-root user, save dated fixtures, then remove every artifact.

    DDFLOW_PROBE_LAN_URL=http://HOST:PORT/v1 python probes/hermes/run_mcp_probes.py --out DIR --version 0.23.3 --date 2026-11-25
"""

from __future__ import annotations

import argparse
import hashlib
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


def _fetch_install(ctx: Path) -> str:
    """Download the install script into the build context and check its digest; "" or why not."""
    script = ctx / "install.sh"
    dl = sh(
        "curl", "-sS", "--fail", "--location", "--max-time", "120", "-o", str(script), INSTALL_URL
    )
    if dl.returncode:
        return f"download failed: {dl.stderr[-200:]}"
    if hashlib.sha256(script.read_bytes()).hexdigest() != INSTALL_SHA256:
        return "install script digest changed: stopping"
    return ""


def _network(net: str, name: str, made: dict) -> tuple[str, str]:
    """Create the internal network; (gateway address, "") or ("", why not). Refuses to touch a name in use."""
    if (
        sh("docker", "network", "inspect", net).returncode == 0
        or sh("docker", "inspect", name).returncode == 0
    ):
        return "", f"{net} or {name} already exists: remove it first (nothing was touched)"
    res = sh(*ISO.network_argv(net))
    if res.returncode:
        return "", f"network create failed: {res.stderr[-200:]}"
    made["net"] = True
    fmt = "--format"
    gw = sh(
        "docker", "network", "inspect", net, fmt, "{{(index .IPAM.Config 0).Gateway}}"
    ).stdout.strip()
    internal = sh("docker", "network", "inspect", net, fmt, "{{.Internal}}").stdout.strip()
    if not gw or internal != "true":
        return "", "the probe network is not an internal network with a gateway: stopping"
    return gw, ""


def _teardown(made: dict, names: tuple[str, str, str], pdir: Path, ctx: Path, fw) -> None:
    """Remove what THIS run created: forwarder, container, network (waits for the container to go), image,
    and the probe directory (its files may belong to the container user: removed from inside a throwaway one)."""
    name, net, tag = names
    if fw:
        fw.stop()
    if made["ctr"]:
        sh("docker", "rm", "-f", name)
    if made["net"]:
        for _ in range(10):
            if sh("docker", "network", "rm", net).returncode == 0:
                break
            time.sleep(3)
    if made["img"]:
        sh("docker", "rmi", "-f", tag)
    sh("docker", "run", "--rm", "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
       "-v", f"{pdir}:/probe", "ubuntu:22.04", "bash", "-c", "rm -rf /probe/* /probe/.[!.]* 2>/dev/null")  # fmt: skip
    for d in (pdir, ctx):
        subprocess.run(["rm", "-rf", str(d)], check=False)


def _args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--date", required=True)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = _args(argv)
    parts = urllib.parse.urlparse(os.environ.get("DDFLOW_PROBE_LAN_URL", ""))
    try:
        port = parts.port  # a malformed port raises ValueError
    except ValueError:
        port = None
    if not (parts.hostname and port):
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
    made = {"net": False, "ctr": False, "img": False}
    fw = None
    try:
        why = _fetch_install(ctx)
        if why:
            sys.stderr.write(why + "\n")
            return 2
        (ctx / "Dockerfile").write_text(ISO.dockerfile(COMMIT))
        built = sh("docker", "build", "-q", "-t", tag, str(ctx))
        made["img"] = built.returncode == 0
        if built.returncode:
            sys.stderr.write(f"image build failed: {built.stderr[-400:]}\n")
            return 1
        gw, why = _network(net, name, made)
        if why:
            sys.stderr.write(why + "\n")
            return 2
        fw = ISO.Forwarder(gw, 0, parts.hostname, port)
        fw.start()
        started = sh(*ISO.run_argv(name, pdir, image=tag, network=net))
        made["ctr"] = (
            True  # `docker run` may create the container and then fail to start it: remove it either way
        )
        if started.returncode:
            sys.stderr.write(f"container start failed: {started.stderr[-200:]}\n")
            return 1
        return _run(R.DockerExec(name), f"http://{gw}:{fw.port}/v1", a, (parts.hostname, gw))
    finally:
        _teardown(made, (name, net, tag), pdir, ctx, fw)


def _run(ex: R.Exec, url: str, a: argparse.Namespace, secrets: tuple[str, ...]) -> int:
    bad = 0
    for p in MCP.build(url):
        res = ex.run(["bash", "-lc", p.cmd], timeout=p.timeout)
        R.save(Path(a.out), p.id, res, version=a.version, date=a.date, secrets=secrets)
        print(f"{p.id}: rc={res.rc} {res.secs:.1f}s")
        bad += (
            1 if res.rc != 0 else 0
        )  # the commands print their own rc: non-zero is docker exec failing
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
