"""Apply an OS confinement to this process, then replace it with a command (B-codex-lane-unconfined-writes).

``python -I -c <boot> <policy.json> -- <command> [args...]`` (`adapters.confine` builds it). The
boot puts the launcher's own ddflow tree first and runs this module, so nothing of the confined
tree is imported. Linux x86_64; ``command`` is an absolute path. EVERY step must succeed before the
command is executed; any failure prints one line to stderr and exits ``NOT_RUN``, never running
the command less confined than asked.

What is applied, in order, all of it inherited by every child and impossible to lift:

* standard input, output and error must be pipes or ``/dev/null`` (an open descriptor is
  judged by no rule); every other inherited descriptor is closed;
* **Landlock** (ABI 4 or newer): files are written only under the policy's ``write`` folders;
  in each ``write_except`` folder only the entries that exist now, are not hidden, are no
  symlink, are not named and hold no file with a second hard link are writable, and nothing can be created or removed
  directly in it; reads are granted everywhere except the ``deny`` paths and the hidden entries of the
  ``deny_hidden`` folders (``allow`` adds some back); TCP ``connect`` only to the policy's ``ports``, ``bind`` to none and nothing may ``listen``;
* **seccomp**: sockets only for IPv4/IPv6 TCP and UDP and for netlink (so no Unix socket, by path
  or abstract name); ``socketpair`` only for connected streams; no ``TCP_FASTOPEN_CONNECT``, no ``MSG_FASTOPEN`` (it connects
  without a ``connect``), no io_uring (it makes sockets past this filter), no System V or POSIX
  message queues or shared memory, no kernel keyring, no ``ptrace`` or ``process_vm_*``.

Not covered by either mechanism, and said where the lane is approved: ``chmod``, ``chown``,
timestamps and extended attributes; UDP; signals to the user's other processes; which HOST an
allowed port reaches; reading whatever is not denied.

The policy (JSON): ``write`` [dir], ``write_except`` [[dir, [name...]]], ``deny`` [path],
``deny_hidden`` [dir], ``allow`` [path], ``ports`` [int], ``canary`` (a path outside every write folder, which must
be impossible to create once confined).
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import stat
import struct
import sys
from pathlib import Path

from . import env as ENV
from . import proc as P

NOT_RUN = 126  #: the wrapper's status when it ran nothing (the shell's "cannot execute")
_MIN_ARGS = 3  #: the policy file, "--" and the command
_LAST_STANDARD = 2  #: standard error, the highest descriptor the command keeps
MIN_ABI = 4  #: the first ABI with TCP port rules

_CREATE, _ADD, _RESTRICT = 444, 445, 446  #: landlock system calls (x86_64)
_RULE_PATH, _RULE_PORT = 1, 2
EXECUTE, WRITE_FILE, READ_FILE, READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
TRUNCATE = 1 << 14
ALL_FS = (1 << 15) - 1
READ = EXECUTE | READ_FILE | READ_DIR
ON_A_FILE = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE
NET_BIND, NET_CONNECT = 1, 2

_PR_SET_SECCOMP, _PR_SET_NO_NEW_PRIVS, _FILTER = 22, 38, 2
_ARCH_X86_64 = 0xC000003E
_ALLOW, _ERRNO, _KILL = 0x7FFF0000, 0x00050000, 0x80000000
_LD, _JEQ, _JGE, _JSET, _JA, _AND, _RET = 0x20, 0x15, 0x35, 0x45, 0x05, 0x54, 0x06
_NR, _ARCH = 0, 4
_X32 = 0x40000000
_MSG_FASTOPEN = 0x20000000
_EACCES, _ENOSYS = 13, 38
_AF_UNIX, _AF_INET, _AF_INET6, _AF_NETLINK = 1, 2, 10, 16
_STREAM, _DGRAM, _SEQPACKET, _TCP, _UDP = 1, 2, 5, 6, 17
_SOCKET, _SOCKETPAIR, _SETSOCKOPT = 41, 53, 54
_TCP_FASTOPEN_CONNECT = 30
#: system calls refused outright, with the error they get
_DENIED = {
    425: _ENOSYS, 426: _ENOSYS, 427: _ENOSYS,  # io_uring_setup, _enter, _register
    29: _EACCES, 30: _EACCES, 31: _EACCES,  # shmget, shmat, shmctl
    64: _EACCES, 65: _EACCES, 66: _EACCES, 220: _EACCES,  # semget, semop, semctl, semtimedop
    68: _EACCES, 69: _EACCES, 70: _EACCES, 71: _EACCES,  # msgget, msgsnd, msgrcv, msgctl
    240: _EACCES, 241: _EACCES,  # mq_open, mq_unlink
    # listen on an unbound socket takes a port with no bind for Landlock to judge
    43: _EACCES, 50: _EACCES, 288: _EACCES,  # accept, listen, accept4
    248: _EACCES, 249: _EACCES, 250: _EACCES,  # add_key, request_key, keyctl
    438: _EACCES,  # pidfd_getfd
    # ptrace, process_vm_readv/writev: Landlock already keeps a lane to its own processes; said
    # again here so it does not rest on one mechanism (or on the host's Yama setting)
    101: _EACCES, 310: _EACCES, 311: _EACCES,
}  # fmt: skip
#: sendto, sendmsg, sendmmsg -> the argument holding their flags
_SEND_FLAGS = {44: 3, 46: 2, 307: 3}


class Refused(Exception):
    """The confinement cannot be applied; the command must not run."""


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def _why() -> str:
    return os.strerror(ctypes.get_errno())


# -- descriptors ---------------------------------------------------------------------------


def _is_null(fd: int) -> bool:
    return os.fstat(fd).st_rdev == Path("/dev/null").stat().st_rdev


def _close_inherited() -> None:
    for fd in (0, 1, 2):
        try:
            mode = os.fstat(fd).st_mode
        except OSError:
            continue
        if stat.S_ISSOCK(mode):
            raise Refused(f"standard descriptor {fd} is a socket")
        # an open descriptor is not judged by any rule below: a file, even read only, or a
        # device would reach past them
        if not (stat.S_ISFIFO(mode) or _is_null(fd)):
            raise Refused(f"standard descriptor {fd} is neither a pipe nor /dev/null")
    # every one that is open, not up to the soft limit: a descriptor can sit above it
    for name in [p.name for p in Path("/proc/self/fd").iterdir()]:
        if int(name) > _LAST_STANDARD:
            with contextlib.suppress(OSError):  # the listing's own descriptor is gone already
                os.close(int(name))


# -- landlock ------------------------------------------------------------------------------


def abi() -> int:
    """The Landlock ABI of this kernel, 0 when there is none."""
    got = _libc().syscall(_CREATE, None, 0, 1)
    return max(got, 0)


def _linked(path: str) -> bool:
    """True when ``path`` is, or holds, a regular file with a second hard link: writing it would
    write the same inode somewhere else. An entry that cannot be read counts as one."""
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode):
            return st.st_nlink > 1
        if not stat.S_ISDIR(st.st_mode):
            return False
        with os.scandir(path) as entries:
            return any(_linked(e.path) for e in entries)
    except (OSError, RecursionError):
        return True


def _readable(folder: str, deny: set[str]):
    """The paths to grant so that everything under ``folder`` but ``deny`` is readable. A
    symlink is skipped: its target is reached through its own path."""
    try:
        with os.scandir(folder) as entries:
            found = sorted(entries, key=lambda e: e.name)
    except OSError:
        return
    for e in found:
        if e.path in deny or e.is_symlink():
            continue
        if any(d.startswith(e.path + "/") for d in deny):
            yield from _readable(e.path, deny)
        else:
            yield e.path


class _Rules:
    def __init__(self, libc) -> None:
        self.libc = libc
        attr = struct.pack("=QQ", ALL_FS, NET_BIND | NET_CONNECT)
        self.fd = libc.syscall(_CREATE, attr, len(attr), 0)
        if self.fd < 0:
            raise Refused(f"the Landlock ruleset cannot be created: {_why()}")

    def path(self, path: str, rights: int, *, required: bool) -> None:
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as e:
            if required:
                raise Refused(f"{path} cannot be opened: {e.strerror}") from None
            return  # not granted: stricter, never wider
        try:
            mode = os.fstat(fd).st_mode
            if stat.S_ISLNK(mode):
                if required:
                    raise Refused(f"{path} is a symbolic link")
                return
            rights = rights if stat.S_ISDIR(mode) else rights & ON_A_FILE
            rule = struct.pack("=Qi", rights, fd)
            if self.libc.syscall(_ADD, self.fd, _RULE_PATH, rule, 0) and required:
                raise Refused(f"no Landlock rule for {path}: {_why()}")
        finally:
            os.close(fd)

    def port(self, port: int) -> None:
        rule = struct.pack("=QQ", NET_CONNECT, int(port))
        if self.libc.syscall(_ADD, self.fd, _RULE_PORT, rule, 0):
            raise Refused(f"no Landlock rule for port {port}: {_why()}")


def _landlock(libc, policy: dict) -> None:
    got = abi()
    if got < MIN_ABI:
        raise Refused(f"the kernel's Landlock ABI is {got or 'absent'}; {MIN_ABI} is needed")
    rules = _Rules(libc)
    for folder in policy["write"]:
        rules.path(folder, ALL_FS, required=True)
    for folder, excluded in policy["write_except"]:
        with os.scandir(folder) as entries:
            for e in sorted(entries, key=lambda e: e.name):
                hidden = e.name.startswith(".")  # judged now, not when the policy was made
                if not (hidden or e.name in excluded or e.is_symlink() or _linked(e.path)):
                    rules.path(e.path, ALL_FS, required=False)
    deny = {str(Path(p).absolute()) for p in policy["deny"]}
    for folder in policy["deny_hidden"]:  # listed now: an entry made since the policy counts
        deny |= {str(p.absolute()) for p in Path(folder).iterdir() if p.name.startswith(".")}
    deny |= {str(Path(p).resolve()) for p in deny}  # a hidden symlink hides its target too
    # /proc is granted with the rest, yet another process's environ and mem stay closed: opening
    # them is a ptrace access check, and Landlock refuses that for every process outside this
    # domain, whatever Yama says (tests/test_adapter_confine.py, with an unconfined control)
    for path in _readable("/", deny):
        rules.path(path, READ, required=False)
    for path in policy["allow"]:
        rules.path(str(Path(path).resolve()), READ, required=False)
    rules.path("/dev/null", READ_FILE | WRITE_FILE | TRUNCATE, required=True)
    for port in policy["ports"]:
        rules.port(port)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0):
        raise Refused(f"no_new_privs cannot be set: {_why()}")
    if libc.syscall(_RESTRICT, rules.fd, 0):
        raise Refused(f"the Landlock ruleset cannot be applied: {_why()}")
    os.close(rules.fd)


# -- seccomp -------------------------------------------------------------------------------


def _arg(n: int) -> int:
    """The offset of the low 32 bits of system call argument ``n``."""
    return 16 + 8 * n


def _load(offset: int) -> tuple:
    return (_LD, 0, 0, offset)


def _ret(value: int) -> tuple:
    return (_RET, 0, 0, value)


def _unless(value: int, *body: tuple) -> list:
    """``body`` runs only when the accumulator equals ``value``; it must end in a return."""
    return [(_JEQ, 0, len(body), value), *body]


def _socket_rules() -> list:
    deny = _ret(_ERRNO | _EACCES)

    def inet(protocol: int) -> list:  # protocol 0 or the type's own one, so no MPTCP or SCTP
        return [_load(_arg(2)), (_JEQ, 2, 0, 0), (_JEQ, 1, 0, protocol), deny, _ret(_ALLOW)]

    by_type = [
        _load(_arg(1)),
        (_AND, 0, 0, 0xF),
        *_unless(_STREAM, *inet(_TCP)),
        *_unless(_DGRAM, *inet(_UDP)),
        deny,
    ]
    netlink = [_load(_arg(2)), *_unless(0, _ret(_ALLOW)), deny]
    return [
        _load(_arg(0)),
        (_JEQ, 2, 0, _AF_INET),
        (_JEQ, 1, 0, _AF_INET6),
        (_JA, 0, 0, len(by_type)),  # not IPv4 or IPv6: go on to netlink
        *by_type,
        *_unless(_AF_NETLINK, *netlink),
        deny,
    ]


def _pair_rules() -> list:
    deny = _ret(_ERRNO | _EACCES)
    return [
        _load(_arg(0)),
        (_JEQ, 1, 0, _AF_UNIX),
        deny,
        _load(_arg(1)),
        (_AND, 0, 0, 0xF),
        (_JEQ, 2, 0, _STREAM),
        (_JEQ, 1, 0, _SEQPACKET),
        deny,
        _ret(_ALLOW),
    ]


def _option_rules() -> list:
    """``setsockopt``: everything but TCP Fast Open's connect option (its level is TCP's)."""
    fast = [
        _load(_arg(2)),
        (_JEQ, 0, 1, _TCP_FASTOPEN_CONNECT),
        _ret(_ERRNO | _EACCES),
        _ret(_ALLOW),
    ]
    return [_load(_arg(1)), *_unless(_TCP, *fast), _ret(_ALLOW)]


def _filter() -> list:
    out = [
        _load(_ARCH),
        (_JEQ, 1, 0, _ARCH_X86_64),
        _ret(_KILL),
        _load(_NR),
        (_JGE, 0, 1, _X32),
        _ret(_ERRNO | _ENOSYS),
    ]
    for nr, error in _DENIED.items():
        out += _unless(nr, _ret(_ERRNO | error))
    for nr, n in _SEND_FLAGS.items():
        out += _unless(
            nr,
            _load(_arg(n)),
            (_JSET, 0, 1, _MSG_FASTOPEN),
            _ret(_ERRNO | _EACCES),
            _ret(_ALLOW),
        )
    out += _unless(_SOCKET, *_socket_rules())
    out += _unless(_SOCKETPAIR, *_pair_rules())
    out += _unless(_SETSOCKOPT, *_option_rules())
    out.append(_ret(_ALLOW))
    return out


def _seccomp(libc) -> None:
    program = _filter()
    blob = b"".join(struct.pack("=HBBI", *i) for i in program)
    buf = ctypes.create_string_buffer(blob, len(blob))

    class Prog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = Prog(len(program), ctypes.cast(buf, ctypes.c_void_p))
    if libc.prctl(_PR_SET_SECCOMP, _FILTER, ctypes.byref(prog), 0, 0):
        raise Refused(f"the seccomp filter cannot be applied: {_why()}")


# -- the run -------------------------------------------------------------------------------


def _verify(libc, canary: str) -> None:
    """The confinement is in force, shown by two attempts that must fail."""
    fd = libc.socket(_AF_UNIX, _STREAM, 0)  # the raw call the filter refuses
    if fd >= 0:
        os.close(fd)
        raise Refused("a Unix socket can still be made")
    if ctypes.get_errno() != _EACCES:  # some other failure proves nothing
        raise Refused(f"whether a Unix socket is refused cannot be told: {_why()}")
    try:
        os.close(os.open(canary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except PermissionError:
        return  # only a refusal is proof; any other error would leave the question open
    Path(canary).unlink()
    raise Refused(f"a file can still be written outside the allowed folders ({canary})")


def apply(policy: dict) -> None:
    """Confine this process to ``policy``; ``Refused`` when any part of it cannot be done."""
    machine = os.uname().machine if sys.platform == "linux" else ""
    if machine != "x86_64":
        raise Refused(f"confinement needs Linux on x86_64, not {sys.platform} {machine}")
    libc = _libc()
    _close_inherited()
    _landlock(libc, policy)
    _seccomp(libc)
    _verify(libc, policy["canary"])


def main(argv: list[str]) -> int:
    try:
        if len(argv) < _MIN_ARGS or argv[1] != "--":
            raise Refused("usage: confine_exec.py <policy.json> -- <command> [args...]")
        policy = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
        apply(policy)
        P.replace_process(argv[2], argv[2:], ENV.DEFAULT.snapshot())
    except (Refused, OSError, ValueError, KeyError, TypeError) as e:
        sys.stderr.write(f"ddflow confinement refused, nothing was run: {e}\n")
    return NOT_RUN


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
