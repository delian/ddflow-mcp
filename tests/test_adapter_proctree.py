"""The process-tree adapter (`adapters.proctree`): which TCP connections leave a lane's
processes, on the real kernel and on a procfs written by the test (fix-B-kilo-run-startup-hang)."""

from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path

import pytest

from ddflow.adapters import proctree as P


def test_connections_of_a_process_tree_are_those_that_leave_it():
    server = socket.create_server(("127.0.0.1", 0))
    child = subprocess.Popen(
        [
            sys.executable, "-c",
            "import socket,sys;a=socket.create_server(('127.0.0.1',0));"
            "b=socket.create_connection(a.getsockname());c=a.accept();"
            f"d=socket.create_connection(('127.0.0.1',{server.getsockname()[1]}));"
            "print(flush=True);sys.stdin.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )  # fmt: skip
    try:
        assert child.stdout is not None
        child.stdout.readline()
        got = P.tree_connections(child.pid)
        if got is None:
            pytest.skip("no procfs here")
        assert got == [server.getsockname()[1]]  # the pair inside the tree is not one
    finally:
        child.kill()
        child.wait()
        server.close()


def _fake_proc(root: Path, namespaces: dict[int, str], rows: dict[str, list[str]]) -> Path:
    """A procfs of a root process (the first pid) and its children, each with one socket whose
    inode is its pid; ``rows`` are the root's tcp tables as (local, remote, inode)."""
    top = next(iter(namespaces))
    for pid, ns in namespaces.items():
        d = root / str(pid)
        (d / "fd").mkdir(parents=True)
        (d / "ns").mkdir()
        (d / "ns" / "net").symlink_to(ns)
        (d / "fd" / "3").symlink_to(f"socket:[{pid}]")
        ppid = 1 if pid == top else top
        (d / "stat").write_text(f"{pid} (c) S {ppid} " + " ".join("0" for _ in range(20)))
    (root / str(top) / "net").mkdir()
    for table, got in rows.items():
        lines = ["header"]
        lines += [f"0: {a} {b} 01 0:0 0:0 0 0 0 {inode} 1" for a, b, inode in got]
        (root / str(top) / "net" / table).write_text("\n".join(lines) + "\n")
    return root


def test_a_process_in_another_network_namespace_makes_the_answer_unknown(tmp_path):
    """Its sockets are in a table that is not read: "none" would restart a lane with a request out."""
    proc = _fake_proc(tmp_path, {10: "net:[1]", 11: "net:[2]"}, {"tcp": []})
    assert P.tree_connections(10, procfs=proc) is None
    assert P.tree_connections(0, procfs=proc) is None


@pytest.mark.parametrize(
    ("order", "mapped", "v4"),
    [
        ("little", "0000000000000000FFFF0000", "0100007F"),
        ("big", "00000000000000000000FFFF", "7F000001"),
    ],
)
def test_the_two_ends_of_a_dual_stack_pair_match_in_the_hosts_byte_order(
    tmp_path, monkeypatch, order, mapped, v4
):
    """Each address word is printed in the host's order, the mapped prefix and the IPv4 one."""
    monkeypatch.setattr(sys, "byteorder", order)
    proc = _fake_proc(
        tmp_path,
        {10: "net:[1]", 11: "net:[1]"},
        {"tcp": [(f"{v4}:1000", f"{v4}:2000", "10")],
         "tcp6": [(f"{mapped}{v4}:2000", f"{mapped}{v4}:1000", "11")]},
    )  # fmt: skip
    assert P.tree_connections(10, procfs=proc) == []


def test_the_other_orders_prefix_is_an_address_of_its_own(tmp_path, monkeypatch):
    """Stripped, it would pass for a socket of the tree's and the connection would be dropped."""
    monkeypatch.setattr(sys, "byteorder", "little")
    far = "00000000000000000000FFFF0100007F"
    proc = _fake_proc(
        tmp_path,
        {10: "net:[1]", 11: "net:[1]"},
        {"tcp": [("0100007F:2000", "0100007F:9999", "11")],
         "tcp6": [(f"{'0' * 32}:1000", f"{far}:2000", "10")]},
    )  # fmt: skip
    assert P.tree_connections(10, procfs=proc) == [0x2000, 0x9999]
