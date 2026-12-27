"""The pty supervisor's logic on fakes (RS-pty-ports): a scripted child, in-memory streams, a poller
that waits on nothing and a clock that moves only when told. Every case is deterministic and
instant, so the hard-to-reach ones (a client that does not read, a partial send, the last output
of a dying child, the order of a takeover, a timer) are plain assertions. The real-process tests in
tests/test_pty_supervisor*.py stay as the integration check that the same logic works on a real pty
and a real socket."""

from __future__ import annotations

import shutil
import signal
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.adapters import fsio
from ddflow.adapters import fsio_beneath as FB
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.adapters.fakes.duplex import FakeEndpoint, FakeStream
from ddflow.adapters.fakes.poller import FakePoller
from ddflow.adapters.fakes.pty import FakeDetach, FakePty, FakePtySession
from ddflow.config import Config
from ddflow.services.ptysup import daemon
from ddflow.services.ptysup import spec as SP
from ddflow.services.ptysup import wire as W
from ddflow.services.ptysup.server import Supervisor

ADDR = "fake://lane"


class FakeLog:
    """What the supervisor needs of an io log, recording the order of what it was given."""

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.failed = ""

    def feed(self, direction, kind, text) -> None:
        self.events.append(("feed", direction, kind, text))

    def frame(self, direction, kind, text) -> int:
        self.events.append(("frame", kind, text))
        return len(self.events)

    def flush(self) -> None:
        self.events.append(("flush",))

    def finish(self, text) -> bool:
        self.events.append(("finish", text))
        return True

    def head(self) -> tuple[int, str]:
        return len(self.events), "h"


class Rig:
    """A supervisor on fakes, and clients that speak its protocol."""

    def __init__(self, tmp: Path, *, owner: str = "", epoch: int = 0, log=None, **knobs) -> None:
        cfg = Config()
        cfg = replace(cfg, pty_sup=replace(cfg.pty_sup, **knobs))
        self.clock = FakeClock()
        self.pty = FakePty()
        self.session: FakePtySession = self.pty.spawn(["lane"], cwd=None, env={}, rows=10, cols=20)  # type: ignore[assignment]
        self.endpoint = FakeEndpoint(**self.stream_kw(knobs))
        self.poller = FakePoller(self.clock)
        self.listener = self.endpoint.listen(ADDR)
        self.log = log
        self.states = 0
        spec = SP.Spec(lane="l", repo=str(tmp), argv=["lane"], owner=owner, epoch=epoch)
        self.sup = Supervisor(
            spec=spec,
            cfg=cfg,
            work_dir=tmp,
            session=self.session,
            listener=self.listener,
            poller=self.poller,
            clock=self.clock,
            io=log,
            on_state=lambda s: setattr(self, "states", self.states + 1),
        )
        self.dec: dict[int, W.Decoder] = {}

    @staticmethod
    def stream_kw(knobs) -> dict:
        return {}

    def step(self, n: int = 1, timeout: float = 0.0) -> bool:
        done = False
        for _ in range(n):
            done = self.sup.step(timeout)
        return done

    def connect(self, **hello) -> FakeStream:
        client = self.endpoint.connect(ADDR, 1.0)
        assert isinstance(client, FakeStream)
        if hello:
            body = {"v": W.PROTOCOL, "mode": "ro", "owner": "", "epoch": 0, "client": "c", **hello}
            client.send_all(W.pack_json(W.HELLO, body))
        self.step(4)  # accept, read the hello, answer it, flush the answer
        return client

    def packets(self, client: FakeStream) -> list[tuple[bytes, bytes]]:
        dec = self.dec.setdefault(id(client), W.Decoder(1 << 24))
        out: list[tuple[bytes, bytes]] = []
        while (data := client.recv(1 << 20)) not in (None, b""):
            out += dec.feed(data)
        return out


def kinds(packets) -> list[bytes]:
    return [k for k, _ in packets]


def refusals(packets) -> list[str]:
    return [W.unjson(p).get("reason", "") for k, p in packets if k == W.REFUSE]


def outputs(packets) -> bytes:
    return b"".join(p for k, p in packets if k == W.OUTPUT)


# -- never blocked by a viewer -------------------------------------------------------------------


def test_a_client_that_does_not_read_is_dropped_while_the_lane_is_drained(tmp_path):
    rig = Rig(tmp_path, client_buffer_bytes=4096)
    rig.endpoint.stream_kw = {"capacity": 128}  # a deaf client: 128 bytes of room, never read
    deaf = rig.connect(mode="ro", replay=0)
    for _ in range(40):
        rig.session.emit(b"x" * 1000)
        rig.step()
    assert rig.session.out == b""  # every byte was read from the pty: the child is never blocked
    assert rig.sup.status()["clients"] == [] and deaf.eof is True  # dropped: its end was closed
    assert rig.sup.out_bytes == 40_000


def test_a_partial_send_is_finished_in_order_across_steps(tmp_path):
    rig = Rig(tmp_path)
    rig.endpoint.stream_kw = {"chunk": 7}  # the stream takes seven bytes at a time
    client = rig.connect(mode="ro", replay=0)
    rig.session.emit(b"abcdefghijklmnopqrstuvwxyz")
    rig.step(200)
    got = rig.packets(client)
    assert (
        outputs(got) == b"abcdefghijklmnopqrstuvwxyz"
    )  # whole, in order, reassembled by the decoder
    assert kinds(got)[0] == W.ACCEPT


def test_the_replay_is_the_tail_of_the_ring_and_no_more_than_asked(tmp_path):
    rig = Rig(tmp_path, ring_bytes=10, replay_bytes=6)
    rig.session.emit(b"0123456789ABCDEF")
    rig.step()
    first = rig.connect(mode="ro")
    assert outputs(rig.packets(first)) == b"ABCDEF"  # the knob's 6 of the ring's last 10
    second = rig.connect(mode="ro", replay=2)
    assert outputs(rig.packets(second)) == b"EF"
    third = rig.connect(mode="ro", replay=0)
    assert outputs(rig.packets(third)) == b""


# -- the end of the lane ------------------------------------------------------------------------


def test_the_last_output_of_a_dying_child_is_read_before_its_exit_is_told(tmp_path):
    log = FakeLog()
    rig = Rig(tmp_path, log=log)
    client = rig.connect(mode="ro", replay=0)
    rig.packets(client)
    rig.session.emit(b"goodbye\r\n")
    rig.session.finish(7)  # printed and exited in the same instant
    rig.step(3)
    got = rig.packets(client)
    assert kinds(got)[-2:] == [W.OUTPUT, W.EXIT] and outputs(got) == b"goodbye\r\n"
    assert W.unjson(got[-1][1])["code"] == 7
    fed = [e for e in log.events if e[0] == "feed"]
    assert fed and "goodbye" in fed[0][3]
    assert (
        log.events[-1][0] == "finish" and "exit 7" in log.events[-1][1]
    )  # the exit frame comes last
    assert [e[0] for e in log.events].index("feed") < [e[0] for e in log.events].index("finish")


def test_the_supervisor_lingers_for_the_attached_then_ends_on_the_clock(tmp_path):
    rig = Rig(tmp_path, exit_linger_s=30.0)
    rig.session.finish(0)
    assert rig.step() is False  # ended, but a client may still want the tail
    rig.clock.advance(29)
    assert rig.step() is False
    rig.clock.advance(2)
    assert rig.step() is True


def test_it_ends_at_once_when_every_client_that_saw_the_exit_has_left(tmp_path):
    rig = Rig(tmp_path, exit_linger_s=30.0)
    client = rig.connect(mode="ro")
    rig.session.finish(0)
    assert rig.step() is False
    client.close()
    assert rig.step(2) is True  # no one left to read it: no waiting out the linger


def test_a_stop_asks_then_kills_after_the_grace_on_the_clock(tmp_path):
    rig = Rig(tmp_path, stop_grace_s=10.0)
    rig.session.ignores.add(signal.SIGTERM)
    rig.sup.note_stop("operator")  # from a signal handler: only a flag
    assert rig.session.signals == []
    rig.step()
    assert rig.session.signals == [signal.SIGTERM] and rig.session.poll() is None
    rig.clock.advance(9)
    rig.step()
    assert rig.session.signals == [signal.SIGTERM]
    rig.clock.advance(2)
    rig.step()
    assert (
        rig.session.signals == [signal.SIGTERM, signal.SIGKILL]
        and rig.session.poll() == -signal.SIGKILL
    )


# -- who may attach, in what order ---------------------------------------------------------------


def test_a_takeover_evicts_the_old_writer_with_a_reason_before_the_new_one_writes(tmp_path):
    rig = Rig(tmp_path, owner="old", epoch=1)
    old = rig.connect(mode="rw", owner="old", epoch=1, client="old-agent")
    assert rig.sup.status()["writer"] == "old-agent"
    rig.packets(old)
    new = rig.connect(mode="rw", owner="new", epoch=2, client="new-agent")
    assert rig.sup.status()["writer"] == "new-agent" and rig.sup.epoch == 2
    assert any("fenced" in r for r in refusals(rig.packets(old)))  # told why, then closed
    assert old.eof or old.closed or rig.sup.status()["clients"][0]["name"] == "new-agent"
    late = rig.connect(mode="ro", owner="old", epoch=1, client="late")
    assert any("stale epoch" in r for r in refusals(rig.packets(late)))
    assert rig.sup.epoch == 2 and kinds(rig.packets(new))[0] == W.ACCEPT


def test_a_refused_adoption_changes_nothing(tmp_path):
    rig = Rig(tmp_path, owner="a", epoch=5)
    person = rig.connect(mode="rw", client="person")  # epoch 0: not judged, holds the lease
    adopter = rig.connect(mode="rw", owner="b", epoch=6, client="adopter")
    assert any("writer lease is held by person" in r for r in refusals(rig.packets(adopter)))
    assert (rig.sup.owner, rig.sup.epoch) == ("a", 5) and rig.sup.status()["writer"] == "person"
    assert person.closed is False


def test_a_second_writer_and_the_client_cap_are_refused_with_reasons(tmp_path):
    rig = Rig(tmp_path, max_clients=2)
    rig.connect(mode="rw", client="first")
    second = rig.connect(mode="rw", client="second")
    assert any("writer lease is held by first" in r for r in refusals(rig.packets(second)))
    rig.connect(mode="ro", client="reader")
    third = rig.connect(mode="ro", client="third")
    assert any("the cap" in r for r in refusals(rig.packets(third)))


def test_a_connection_that_never_speaks_is_dropped_exactly_at_the_hello_timeout(tmp_path):
    rig = Rig(tmp_path, hello_timeout_s=5.0)
    silent = rig.connect()
    rig.clock.advance(4.9)
    rig.step()
    assert silent.eof is False and not silent.closed
    rig.clock.advance(0.2)
    rig.step()
    assert rig.sup.clients == {}


def test_a_peer_that_is_not_this_user_gets_no_slot_and_no_reply(tmp_path):
    rig = Rig(tmp_path)
    rig.endpoint.stream_kw = {"trusted": False}
    stranger = rig.connect(mode="rw")
    assert rig.sup.clients == {} and rig.packets(stranger) == []


# -- input ---------------------------------------------------------------------------------------


def test_input_reaches_the_child_only_from_the_writer_and_is_capped(tmp_path):
    rig = Rig(tmp_path, input_buffer_bytes=1024)
    writer = rig.connect(mode="rw", client="w")
    reader = rig.connect(mode="ro", client="r")
    reader.send_all(W.pack(W.INPUT, b"nope"))
    writer.send_all(W.pack(W.INPUT, b"yes\n"))
    rig.step(3)
    assert bytes(rig.session.written) == b"yes\n"
    assert any("writer lease" in r for r in refusals(rig.packets(reader)))
    rig.session.stall_input()  # the child stops reading
    writer.send(W.pack(W.INPUT, b"a" * 1000))
    writer.send(W.pack(W.INPUT, b"b" * 1000))
    rig.step(4)
    assert any(
        "input refused" in r for r in refusals(rig.packets(writer))
    )  # said, not silently dropped
    assert len(rig.sup.pending_in) <= 1024


def test_a_resize_by_the_writer_reaches_the_pty_and_a_reader_cannot(tmp_path):
    rig = Rig(tmp_path)
    writer = rig.connect(mode="rw", rows=40, cols=100)
    assert rig.session.sizes[-1] == (40, 100)
    assert signal.SIGWINCH in rig.session.signals  # an attach asks the lane to repaint
    reader = rig.connect(mode="ro")
    reader.send(W.pack_json(W.RESIZE, {"rows": 5, "cols": 5}))
    rig.step(2)
    assert rig.session.sizes[-1] == (40, 100)
    assert any("resize needs" in r for r in refusals(rig.packets(reader)))
    assert writer is not None


def test_a_broken_client_stream_is_dropped_quietly_and_the_lane_goes_on(tmp_path):
    rig = Rig(tmp_path)
    client = rig.connect(mode="rw")
    client.peer.error = "reset"  # type: ignore[union-attr]
    rig.session.emit(b"still running")
    rig.step(3)
    assert rig.sup.clients == {} and rig.session.poll() is None
    assert rig.sup.out_bytes == len(b"still running")


def test_the_supervisor_package_imports_no_operating_system_module():
    """r-hexagonal-clean-architecture: ptysup reaches the OS only through ports (adapters.pty,
    adapters.duplex, adapters.poller, adapters.proc, adapters.clock, adapters.fsio), so none of the
    modules below may be imported by a module of the package."""
    import ast

    banned = {"os", "socket", "termios", "tty", "selectors", "select", "fcntl", "pty", "subprocess"}
    root = Path(__file__).resolve().parents[1] / "ddflow" / "services" / "ptysup"
    found = []
    for path in sorted(root.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom) and not node.level
                else []
            )
            found += [f"{path.name}: {n}" for n in names if n.split(".")[0] in banned]
    assert not found, found


def test_a_backend_is_swapped_by_passing_ports_not_by_editing_the_supervisor(tmp_path):
    """The daemon takes its ports as an argument: a fake pty, endpoint, poller and detach run a whole
    lane with no real descriptor (the wiring module only chooses the defaults)."""
    import os

    from ddflow.adapters.fakes.pty import FakeDetach
    from ddflow.services.ptysup import daemon as DM
    from ddflow.services.ptysup import wiring

    repo = tmp_path / "proj"
    repo.mkdir()
    work = repo / ".ddflow" / "local" / "work" / "lane-x"
    folder = SP.ensure_folder(work)
    assert not isinstance(folder, str)
    SP.write_spec(work, SP.Spec(lane="lane-x", repo=str(repo), argv=["echo-child"]))
    pty = FakePty(script=lambda s: (s.emit(b"hello\r\n"), s.finish(0)))
    detach = FakeDetach()
    clock = FakeClock()
    ports = wiring.Ports(pty, FakeEndpoint(), FakePoller(clock), detach, clock)
    os.environ.pop("DDFLOW_AGENT", None)
    code = DM.serve(folder / SP.SPEC, daemonize=False, ports=ports)
    assert code == 0 and len(pty.sessions) == 1
    state = SP.read_state(work)
    assert state is not None and state["status"] == "exited" and state["exit_code"] == 0
    assert ("handle_stop",) in detach.calls  # the stop handlers went through the port


# -- its socket is gone: nobody can reach the lane any more (Bpty-supervisor-orphan) --------------


def test_a_lane_nobody_can_reach_is_stopped_after_the_grace(tmp_path):
    log = FakeLog()
    rig = Rig(tmp_path, log=log, exit_linger_s=0.0, stop_grace_s=10.0)
    rig.step()
    rig.listener.leads_here = False
    rig.clock.advance(1.5)  # it looks once in a tenth of the grace
    rig.step()
    rig.clock.advance(9)
    rig.step()
    assert rig.session.signals == []
    rig.clock.advance(2)
    rig.step()
    assert rig.session.signals == [signal.SIGTERM]
    assert rig.step(2) is True
    assert any("socket" in e[-1] for e in log.events if e[0] == "finish"), log.events


def test_a_socket_lost_before_the_first_look_is_missed_too(tmp_path):
    rig = Rig(tmp_path, stop_grace_s=10.0)
    rig.listener.leads_here = False
    rig.step()
    rig.clock.advance(11)
    rig.step()
    assert rig.session.signals == [signal.SIGTERM]


def test_a_socket_that_can_be_reached_again_in_time_stops_nothing(tmp_path):
    rig = Rig(tmp_path, stop_grace_s=10.0)
    for here, seconds in ((False, 0), (True, 9), (False, 9), (False, 9)):
        rig.listener.leads_here = here
        rig.clock.advance(seconds)
        rig.step()
    assert rig.session.signals == []


@pytest.mark.parametrize(("before", "stopped"), [(False, True), (True, False)])
def test_what_cannot_be_told_is_as_it_was(tmp_path, before, stopped):
    rig = Rig(tmp_path, stop_grace_s=10.0)
    rig.listener.leads_here = before
    rig.step()
    rig.listener.leads_here = None
    for _ in range(3):
        rig.clock.advance(6)
        rig.step()
    assert bool(rig.session.signals) is stopped


def test_a_lane_that_somebody_is_attached_to_goes_on_without_its_socket(tmp_path):
    rig = Rig(tmp_path, stop_grace_s=10.0)
    client = rig.connect(mode="ro")
    rig.listener.leads_here = False
    for _ in range(3):
        rig.clock.advance(20)
        rig.step()
    assert rig.session.signals == []
    client.close()
    rig.step(2)
    for seconds in (1.5, 11):  # it notices, then waits the grace
        rig.clock.advance(seconds)
        rig.step()
    assert rig.session.signals == [signal.SIGTERM], "the last one left"


def _write(rig, tmp_path, folder: int) -> dict | None:
    daemon._state(rig.sup, rig.sup.spec, tmp_path, folder)
    return SP.read_state(tmp_path)


def test_the_last_state_is_written_before_the_socket_is_closed(tmp_path):
    """While it answers, no replacement can have the folder's state file."""
    rig = Rig(tmp_path, exit_linger_s=0.0)
    seen = []
    rig.sup.on_state = lambda _s: seen.append(rig.listener.closed)
    rig.session.finish(0)
    rig.sup.run()
    assert rig.listener.closed and seen and not any(seen)


def test_a_state_goes_into_the_folder_it_started_with_or_nowhere(tmp_path):
    home = SP.folder(tmp_path)
    home.mkdir()
    rig = Rig(tmp_path)
    folder = FB.open_folder(home)
    try:
        assert _write(rig, tmp_path, folder)
        shutil.rmtree(home)
        assert _write(rig, tmp_path, folder) is None and not home.exists()
        home.mkdir()  # a replacement's
        assert _write(rig, tmp_path, folder) is None
    finally:
        FB.close_fd(folder)


def test_a_state_is_not_written_from_the_moment_the_socket_is_lost(tmp_path):
    """Not only from the next look on: a client that leaves writes one, too."""
    SP.folder(tmp_path).mkdir()
    rig = Rig(tmp_path)
    rig.step()
    rig.listener.leads_here = False  # no look since
    folder = FB.open_folder(SP.folder(tmp_path))
    assert _write(rig, tmp_path, folder) is None
    FB.close_fd(folder)


class _Swapping(FakeEndpoint):
    """The folder is replaced, or hidden, right after the socket was made in it."""

    here: bool | None = False

    def listen(self, address, backlog=16):
        got = super().listen(address, backlog)
        got.leads_here = self.here
        return got


@pytest.mark.parametrize(("here", "why"), [(False, "replaced"), (None, "could not be looked at")])
def test_a_start_whose_folder_is_replaced_under_it_fails(tmp_path, here, why):
    """Its state would go where no one looks for it, and a next start would remove a live socket."""
    SP.folder(tmp_path).mkdir()
    endpoint = _Swapping()
    endpoint.here = here
    with pytest.raises(FileNotFoundError, match=why):
        daemon._place(SimpleNamespace(endpoint=endpoint), tmp_path)
    assert all(x.closed for x in endpoint.listeners.values())


@pytest.mark.parametrize("live", [True, False])
def test_a_refused_start_leaves_a_live_supervisors_state(tmp_path, monkeypatch, live):
    SP.folder(tmp_path).mkdir()
    SP.write_json(SP.folder(tmp_path) / SP.STATE, {"status": "running", "supervisor_pid": 1})
    monkeypatch.setattr(SP, "supervisor_alive", lambda st: live and bool(st))
    ports = SimpleNamespace(endpoint=FakeEndpoint())
    daemon._failed(SP.Spec(lane="l", repo=str(tmp_path), argv=["x"]), tmp_path, ports, "taken")
    assert SP.read_state(tmp_path)["status"] == ("running" if live else "failed")


def test_a_refused_start_writes_no_state_while_another_one_has_the_socket(tmp_path):
    """One from before there was a lock has its socket first and writes its state after it."""
    SP.folder(tmp_path).mkdir()
    ports = SimpleNamespace(endpoint=FakeEndpoint())
    other = ports.endpoint.listen(str(SP.socket_path(tmp_path)))
    spec = SP.Spec(lane="l", repo=str(tmp_path), argv=["x"])
    daemon._failed(spec, tmp_path, ports, "taken")
    assert SP.read_state(tmp_path) is None
    other.close()
    daemon._failed(spec, tmp_path, ports, "no such command")
    assert SP.read_state(tmp_path)["status"] == "failed"


class _Full(FakePoller):
    """No descriptor can be watched (the table is full)."""

    def register(self, *a, **k):
        raise OSError(24, "too many open files")


def _fails(monkeypatch, tmp_path, poller, clock):
    """A whole start on fakes that fails after its socket was made: its exit code, endpoint, session."""
    SP.ensure_folder(tmp_path)
    path = SP.write_spec(tmp_path, SP.Spec(lane="l", repo=str(tmp_path), argv=["x"]))
    pty, endpoint = FakePty(), FakeEndpoint()
    monkeypatch.setattr(daemon, "CLOCK", clock)
    code = daemon.serve(path, ports=daemon.Ports(pty, endpoint, poller, FakeDetach(), clock))
    return code, endpoint, pty.sessions[0]


@pytest.mark.parametrize("running", [False, True], ids=["before its state", "after it"])
def test_a_start_that_fails_after_its_socket_was_made_says_why(tmp_path, monkeypatch, running):
    """The socket, or the state, that is there then is its own: no other supervisor's to be kept."""
    clock = FakeClock()
    if running:
        monkeypatch.setattr(
            Supervisor, "run", lambda self: (_ for _ in ()).throw(OSError(5, "too many open files"))
        )
    poller = FakePoller(clock) if running else _Full(clock)
    code, endpoint, session = _fails(monkeypatch, tmp_path, poller, clock)
    state = SP.read_state(tmp_path)
    assert code == 1 and state["status"] == "failed" and "too many open files" in state["reason"]
    assert all(x.closed for x in endpoint.listeners.values())
    assert signal.SIGKILL in session.signals, "the lane was left with nobody to look after it"


def test_who_does_not_get_the_lanes_lock_writes_no_state(tmp_path, capsys):
    """The one that holds it may be about to write its first."""
    SP.ensure_folder(tmp_path)
    spec = SP.Spec(lane="l", repo=str(tmp_path), argv=["x"], settings={"start_timeout_s": 0.1})
    path = SP.write_spec(tmp_path, spec)
    with fsio.file_lock(tmp_path / SP.ALIVE, 0):
        assert daemon.serve(path, ports=SimpleNamespace()) == 1
    assert SP.read_state(tmp_path) is None
    assert "still running" in capsys.readouterr().err


def test_a_lock_that_cannot_be_opened_is_said_at_once(tmp_path):
    """The launcher would wait its whole time for a state that nobody writes."""
    SP.ensure_folder(tmp_path)
    path = SP.write_spec(tmp_path, SP.Spec(lane="l", repo=str(tmp_path), argv=["x"]))
    (tmp_path / SP.ALIVE).mkdir()
    assert daemon.serve(path, ports=SimpleNamespace(endpoint=FakeEndpoint())) == 1
    state = SP.read_state(tmp_path)
    assert state["status"] == "failed" and "IsADirectoryError" in state["reason"]
