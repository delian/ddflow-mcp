"""The `Endpoint` port: the same cases against `UnixEndpoint` (a real socket) and `FakeEndpoint`
(in memory), then what only the real adapter and only the fake can show."""

from __future__ import annotations

import contextlib
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path

import pytest

from ddflow.adapters import duplex as D
from ddflow.adapters.duplex import ENDPOINTS, Endpoint, Listener, Stream, StreamError, UnixEndpoint
from ddflow.adapters.fakes import FAKES
from ddflow.adapters.fakes.duplex import FakeEndpoint, FakeStream


def _address(ep: Endpoint) -> str:
    if isinstance(ep, FakeEndpoint):
        return "fake://one"
    return str(Path(tempfile.mkdtemp(prefix="dx")) / "s.sock")


def _accept(listener: Listener) -> Stream:
    end = time.monotonic() + 5
    while time.monotonic() < end:
        got = listener.accept()
        if got is not None:
            return got
        time.sleep(0.01)
    raise AssertionError("no client was accepted")


def _recv(stream: Stream, want: int) -> bytes:
    """Read until ``want`` bytes are in (a real socket may deliver in pieces)."""
    out = b""
    end = time.monotonic() + 5
    while len(out) < want and time.monotonic() < end:
        got = stream.recv(want - len(out), 0.05)
        if got == b"":
            break
        out += got or b""
    return out


def endpoint_conformance(ep: Endpoint) -> None:
    """What every Endpoint does, real or fake."""
    assert ep.unsupported() == ""
    address = _address(ep)
    listener = ep.listen(address)
    assert listener.accept() is None  # nobody has connected: None, not a wait
    client = ep.connect(address, 2.0)
    server = _accept(listener)
    assert server.peer_is_me() and client.peer_is_me()
    assert client.recv(10, 0.0) is None  # nothing sent: None
    assert client.send(b"hello") == 5 and server.send(b"world!") == 6
    assert _recv(server, 5) == b"hello" and _recv(client, 6) == b"world!"
    client.send_all(b"all of this", 2.0)
    assert _recv(server, 11) == b"all of this"
    assert isinstance(client.fileno(), int) and isinstance(listener.fileno(), int)
    client.close()
    client.close()  # closing twice is harmless
    assert _recv(server, 1) == b""  # the peer closed: the end, not an error
    server.close()
    with pytest.raises(StreamError):
        ep.listen(address)  # a live listener already serves it
    listener.close()
    listener.close()
    with pytest.raises(StreamError):
        ep.connect(address, 0.5)  # nothing answers any more


CONFORMANCE = {
    "Endpoint": {"real": lambda monkeypatch: UnixEndpoint(), "cases": endpoint_conformance}
}


def test_the_adapter_and_the_fake_satisfy_the_port():
    assert Endpoint in FakeEndpoint.__mro__ and FAKES["Endpoint"] is FakeEndpoint
    assert ENDPOINTS["unix"] is UnixEndpoint and UnixEndpoint.name == "unix"
    assert isinstance(FakeStream(), Stream)


# -- the unix adapter ---------------------------------------------------------------------------


@pytest.fixture
def sock_dir(tmp_path):
    d = tmp_path / "s"
    d.mkdir(mode=0o700)
    return d


def test_the_socket_is_private_and_a_stale_file_is_replaced_but_a_live_one_is_not(sock_dir):
    ep = UnixEndpoint()
    path = sock_dir / "p.sock"
    listener = ep.listen(str(path))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(StreamError, match="live"):
        ep.listen(str(path))
    listener.close()
    assert not path.exists()  # closing a listener removes its socket file
    path.write_text("stale")  # a dead server's leftover
    D.listen_unix(path).close()


def test_a_symlink_is_never_followed(sock_dir):
    target = sock_dir / "real"
    target.write_text("x")
    link = sock_dir / "l.sock"
    link.symlink_to(target)
    with pytest.raises(StreamError, match="symlink"):
        UnixEndpoint().listen(str(link))


def test_a_path_longer_than_a_socket_address_still_binds(tmp_path):
    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    ep = UnixEndpoint()
    listener = ep.listen(str(deep / "pty.sock"))
    client = ep.connect(str(deep / "pty.sock"), 2.0)
    assert _accept(listener).peer_is_me()
    client.close()
    listener.close()


def test_a_path_of_every_length_around_the_limit_binds():
    """Also where the path fits a socket address and the longer private name beside it does not."""
    ep = UnixEndpoint()
    with tempfile.TemporaryDirectory(dir="/tmp") as top:  # the lengths need a short start
        for length in range(85, 125):
            folder = Path(top) / ("d" * (length - len(top) - len("//s")))
            folder.mkdir()
            address = str(folder / "s")
            assert len(address) == length
            listener = ep.listen(address)
            ep.connect(address, 2.0).close()
            assert listener.reachable() is True, length
            listener.close()


def test_a_broken_stream_raises_stream_error_and_would_block_answers_zero(sock_dir):
    ep = UnixEndpoint()
    listener = ep.listen(str(sock_dir / "b.sock"))
    client = ep.connect(str(sock_dir / "b.sock"), 2.0)
    server = _accept(listener)
    sent = 0
    while (n := client.send(b"x" * 65536)) > 0:  # nobody reads: the buffer fills, send says 0
        sent += n
        assert sent < 1 << 28, "send never reported a full buffer"
    server.close()
    with pytest.raises(StreamError):
        for _ in range(50):
            client.send(b"y")
    client.close()
    listener.close()


def test_a_send_all_that_cannot_fit_in_time_fails_instead_of_hanging(sock_dir):
    ep = UnixEndpoint()
    listener = ep.listen(str(sock_dir / "t.sock"))
    client = ep.connect(str(sock_dir / "t.sock"), 2.0)
    _accept(listener)
    start = time.monotonic()
    with pytest.raises(StreamError):
        client.send_all(b"z" * (1 << 26), 0.3)
    assert time.monotonic() - start < 5
    client.close()
    listener.close()


def test_connecting_to_nothing_is_a_stream_error(sock_dir):
    with pytest.raises(StreamError):
        UnixEndpoint().connect(str(sock_dir / "none.sock"), 0.5)
    assert UnixEndpoint().unsupported() == ""


# -- the fake -------------------------------------------------------------------------------------


def test_the_fake_makes_a_slow_peer_a_partial_send_and_a_full_buffer_visible():
    a, b = FakeStream.pair(capacity=10, chunk=4)
    assert a.send(b"0123456789") == 4  # one send takes at most `chunk`
    assert (
        a.send(b"456789ABCD") == 4 and a.send(b"89ABCD") == 2
    )  # then the peer's room (10) is full
    assert a.send(b"more") == 0  # a peer that does not read: 0, not a wait
    assert b.recv(100) == b"01234567" + b"89"
    assert a.send(b"more") == 4  # room again


def test_the_fake_scripts_eof_error_and_an_untrusted_peer():
    a, b = FakeStream.pair(trusted=False)
    assert not a.peer_is_me()
    a.send(b"tail")
    a.close()
    assert (
        b.recv(2) == b"ta" and b.recv(10) == b"il" and b.recv(10) == b""
    )  # data first, then the end
    c, d = FakeStream.pair()
    d.error = "reset"
    with pytest.raises(StreamError):
        d.recv(1)
    with pytest.raises(StreamError):
        d.send(b"x")
    d.error = ""
    c.close()
    with pytest.raises(StreamError):
        c.recv(1)  # a closed stream raises on use


def test_the_fake_endpoint_refuses_what_a_real_one_would():
    ep = FakeEndpoint()
    with pytest.raises(StreamError):
        ep.connect("nowhere", 1.0)
    ep.listen("a")
    with pytest.raises(StreamError):
        ep.listen("a")
    assert len(ep.clients) == 0


def _listening(tmp_path):
    path = tmp_path / "s"
    return path, D.UnixEndpoint().listen(str(path))


def test_a_listener_knows_when_its_address_leads_elsewhere(tmp_path):
    path, first = _listening(tmp_path)
    assert first.reachable()
    path.unlink()
    assert not first.reachable()
    second = D.UnixEndpoint().listen(str(path))
    assert second.reachable() and not first.reachable()
    first.close()
    assert path.exists() and second.reachable(), "it removes only its own file"
    second.close()
    assert not path.exists()
    second.close()


def _denied(*_a):
    raise PermissionError(13, "no")


def test_a_listener_whose_folder_is_gone_or_hidden(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    _path, listener = _listening(home)
    monkeypatch.setattr(D, "_file_at", _denied)
    assert listener.reachable() is None, "it cannot be told"
    monkeypatch.undo()
    shutil.rmtree(home)
    assert not listener.reachable()
    listener.close()


@pytest.mark.parametrize("folder_too", [False, True])
def test_a_place_taken_while_a_socket_is_made_stays_the_others(tmp_path, monkeypatch, folder_too):
    """Another listener comes first, in the same folder or in one made again at its path."""
    path = tmp_path / "home" / "s"
    path.parent.mkdir()
    real, others = D.os.link, []
    monkeypatch.setattr(
        D, "_alone", lambda _f: contextlib.nullcontext()
    )  # another program, without the lock

    def taken(*args, **kw):
        monkeypatch.setattr(D.os, "link", real)
        if folder_too:
            shutil.rmtree(path.parent)
            path.parent.mkdir()
        others.append(D.UnixEndpoint().listen(str(path)))
        real(*args, **kw)

    monkeypatch.setattr(D.os, "link", taken)
    with pytest.raises(StreamError):
        D.UnixEndpoint().listen(str(path))
    assert others[0].reachable() and [p.name for p in path.parent.iterdir()] == ["s"]
    others[0].close()


def test_a_live_listener_too_busy_to_answer_keeps_its_place(tmp_path):
    """Its queue is full, or its process is stopped: that is no proof that it is dead."""
    ep, address = UnixEndpoint(), str(tmp_path / "s")
    busy = ep.listen(address, backlog=0)
    waiting = ep.connect(address, 0.2)
    with pytest.raises(StreamError):
        ep.connect(address, 0.2)
    with pytest.raises(StreamError, match="live"):
        ep.listen(address)
    assert busy.reachable() is True
    waiting.close()
    busy.close()


@pytest.mark.parametrize("address", ["", ".", "/"])
def test_an_address_without_a_file_name_is_refused_and_opens_nothing(monkeypatch, address):
    monkeypatch.setattr(D, "open_folder", lambda p: pytest.fail("a folder was opened"))
    monkeypatch.setattr(D.socket, "socket", lambda *a: pytest.fail("a socket was made"))
    with pytest.raises(StreamError, match="no socket file"):
        UnixEndpoint().listen(address)


def test_a_file_that_has_the_private_name_already_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(D.secrets, "token_hex", lambda n: "taken")
    other = tmp_path / ".taken"
    other.write_text("someone's")
    with pytest.raises(StreamError):
        UnixEndpoint().listen(str(tmp_path / "s"))
    assert other.read_text() == "someone's" and not (tmp_path / "s").exists()


def test_a_file_that_comes_into_the_place_meanwhile_is_kept(tmp_path, monkeypatch):
    path, real = tmp_path / "s", D.os.link

    def written(*args, **kw):
        path.write_text("mine")
        real(*args, **kw)

    monkeypatch.setattr(D.os, "link", written)
    with pytest.raises(StreamError):
        D.UnixEndpoint().listen(str(path))
    assert path.read_text() == "mine"


def test_a_closing_listener_removes_nothing_from_a_folder_made_again(tmp_path):
    path = tmp_path / "home" / "s"
    path.parent.mkdir()
    old = D.UnixEndpoint().listen(str(path))
    shutil.rmtree(path.parent)
    path.parent.mkdir()
    new = D.UnixEndpoint().listen(str(path))
    old.close()
    assert new.reachable()
    new.close()


def test_a_touched_socket_is_the_same_socket(tmp_path):
    path, listener = _listening(tmp_path)
    D.os.utime(path, (1, 1))
    assert listener.reachable()
    listener.close()


def test_nobody_can_take_the_place_of_a_listener_that_closes(tmp_path, monkeypatch):
    path, listener = _listening(tmp_path)
    real, tried = D.os.unlink, []
    monkeypatch.setattr(
        D, "_alone", lambda _f: contextlib.nullcontext()
    )  # another program, without the lock

    def meanwhile(name, *a, **k):
        if name == path.name and not tried:
            tried.append(True)
            with pytest.raises(StreamError):  # it still answers
                D.UnixEndpoint().listen(str(path))
        return real(name, *a, **k)

    monkeypatch.setattr(D.os, "unlink", meanwhile)
    listener.close()
    assert tried and not path.exists()


def test_two_that_find_the_same_stale_socket_come_one_after_the_other(tmp_path, monkeypatch):
    """The second must not remove what the first has put there since it looked."""
    path = tmp_path / "s"
    D.listen_unix(path).close()  # a dead server's file
    answers, got, second = D._answers, [], []

    def try_too():
        try:
            got.append(D.UnixEndpoint().listen(str(path)))
        except StreamError as exc:
            got.append(exc)

    def slow(p):
        said = answers(p)
        if not second:
            second.append(threading.Thread(target=try_too))
            second[0].start()
            second[0].join(0.5)  # it waits, or it would be done by now
        return said

    monkeypatch.setattr(D, "_answers", slow)
    first = D.UnixEndpoint().listen(str(path))
    second[0].join(10)
    assert first.reachable() and isinstance(got[0], StreamError), got
    first.close()


@pytest.mark.parametrize("broken", ["socket", "folder", "bind"])
def test_a_socket_that_cannot_be_made_leaves_nothing_open(tmp_path, monkeypatch, broken):
    def fails(*_a, **_k):
        raise OSError(24, "too many open files")

    before = sorted(Path("/proc/self/fd").iterdir())
    with monkeypatch.context() as m:
        if broken == "socket":
            m.setattr(D.socket, "socket", fails)
        elif broken == "folder":
            m.setattr(D, "open_folder", fails)
        else:
            m.setattr(D, "_address", fails)
        with pytest.raises(StreamError):
            D.UnixEndpoint().listen(str(tmp_path / "s"))
    assert sorted(Path("/proc/self/fd").iterdir()) == before and not list(tmp_path.iterdir())


def test_a_live_socket_in_a_folder_that_is_renamed_meanwhile_is_kept(tmp_path, monkeypatch):
    home, moved = tmp_path / "home", tmp_path / "moved"
    home.mkdir()
    live = D.UnixEndpoint().listen(str(home / "s"))
    real = D._make_room

    def renamed(path, folder):
        home.rename(moved)
        home.mkdir()
        real(path, folder)

    monkeypatch.setattr(D, "_make_room", renamed)
    with pytest.raises(StreamError):
        D.UnixEndpoint().listen(str(home / "s"))
    assert (moved / "s").exists() and not list(home.iterdir())
    D.UnixEndpoint().connect(str(moved / "s"), 1).close()
    live.close()
