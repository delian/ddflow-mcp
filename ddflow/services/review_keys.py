"""Where a reviewer's (or a lane's) API key comes from: the environment, then a key file.

One resolver for every kind (openai, anthropic, gemini) and for the lane endpoint, so the
rules live once (r-reuse-core). An explicit environment variable wins, then a valid configured
file; a kind's implicit standard variable is used when no file is configured or the file cannot
supply a key. Every agent and run can therefore find a key without exporting it first.

The rules, ssh-style, because this handles a secret:

* the file must be a regular file OWNED by the current user and not readable or writable
  by group or others (mode & 0o077 == 0); anything else is refused with the reason;
* a symlink is followed and the TARGET is held to the same test;
* the test runs on the opened descriptor (`fstat`), so the file cannot change between the
  check and the read;
* a leading ``~`` is the operator's home, also in a launched lane, whose own HOME is private;
* it is read at call time and never cached;
* the VALUE is returned only in `KeyResult.value`, which `repr` hides; every reason text
  names the path and never the content. `scrub` removes a value from text a server echoed.

The path is data; the value never is.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

from ..adapters.env import DEFAULT as ENV
from ..adapters.reviewer_clients import CLIENTS
from ..config_sections._layers import LOCAL_DIR, layer_exists, read_toml
from ..infra import git
from .approvals._harness_scan import OPERATOR_HOME_ENV, operator_home

#: A safety bound on what is read from a key file (a real key is under a kilobyte); not a
#: tunable: a file larger than this is not a key file.
MAX_KEY_FILE_BYTES = 16384


class KeyResult:
    """The key (``value``) or why there is none (``reason``). ``source`` is ``env`` or ``file``.

    Deliberately NOT a dataclass: `dataclasses.asdict` and the generated `__eq__` and
    `__repr__` would reach the value. `repr`, `str` and pickling name the source alone;
    `vars` fails (no `__dict__`) and `__getstate__` refuses; `.value` is the one way in:
    pass it to the request and nowhere else."""

    __slots__ = ("_value", "reason", "source")

    def __init__(self, value: str = "", reason: str = "", source: str = "") -> None:
        self._value, self.reason, self.source = value, reason, source

    @property
    def value(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __repr__(self) -> str:
        return f"KeyResult(source={self.source!r}, reason={self.reason!r}, value=<hidden>)"

    def __reduce__(self):
        raise TypeError("a KeyResult holds a secret and is not serialised")

    def __getstate__(self):
        raise TypeError("a KeyResult holds a secret and is not serialised")


def _home_of(environ: Mapping[str, str]) -> str:
    """What a leading ``~`` means in ``environ``: the operator's home, which a launched lane is told
    apart from its own private HOME (Bbc496976b2; the operator's decision, Q69436f76f6)."""
    return environ.get(OPERATOR_HOME_ENV) or environ.get("HOME", "")


def _expand(path: str, home: str | None = None) -> Path:
    """``path`` with a leading ``~`` expanded: against ``home`` when given (`_home_of` another
    environment), else against the operator's home as this process knows it."""
    home = home or operator_home()
    if home and (path == "~" or path.startswith("~/")):
        return Path(home + path[1:])
    return Path(os.path.expanduser(path))


def _refusal(path: Path, st: os.stat_result) -> str:
    """Why ``st`` (the opened file's stat) is not an acceptable key file, or ``""``."""
    if not stat.S_ISREG(st.st_mode):
        return f"key file {path} is not a regular file"
    if st.st_uid != os.geteuid():
        return f"key file {path} is not owned by the current user; refusing to read it"
    if st.st_mode & 0o077:
        return (
            f"key file {path} is accessible by group or others "
            f"(mode {stat.S_IMODE(st.st_mode):04o}); refusing to read it: chmod 600 {path}"
        )
    return ""


def read_key_file(path: str, home: str | None = None) -> KeyResult:
    """The key in ``path`` (``~`` against ``home`` when given), or the reason it cannot be used.
    Never raises."""
    p = _expand(path, home)
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return KeyResult(reason=f"key file {p} does not exist")
    except ValueError:  # an embedded NUL in the path
        return KeyResult(reason="key file path is not a valid path")
    except OSError as exc:
        return KeyResult(reason=f"key file {p} cannot be opened ({exc.strerror or 'error'})")
    try:
        why = _refusal(p, os.fstat(fd))
        if why:
            return KeyResult(reason=why)
        data = os.read(fd, MAX_KEY_FILE_BYTES + 1)
    except OSError as exc:
        return KeyResult(reason=f"key file {p} cannot be read ({exc.strerror or 'error'})")
    finally:
        os.close(fd)
    if len(data) > MAX_KEY_FILE_BYTES:
        return KeyResult(reason=f"key file {p} is too large to be a key")
    try:
        text = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return KeyResult(reason=f"key file {p} is not valid UTF-8 text")
    if not text:
        return KeyResult(reason=f"key file {p} is empty")
    if not text.isprintable() or any(c.isspace() for c in text):
        return KeyResult(
            reason=f"key file {p} is not a single printable word; expected the key alone"
        )
    return KeyResult(value=text, source="file")


def _read_env(name: str, environ: Mapping[str, str] | None) -> KeyResult:
    """Read and validate one variable, returning an empty result when it is unset."""
    if not name:
        return KeyResult()
    val = ENV.get(name, "") if environ is None else environ.get(name, "")
    if not val:
        return KeyResult()
    if not val.isprintable() or any(c.isspace() for c in val):
        return KeyResult(reason=f"${name} holds a control or whitespace character; not a key")
    return KeyResult(value=val, source="env")


def resolve_key(
    env_name: str,
    key_file: str = "",
    default_env: str = "",
    *,
    environ: Mapping[str, str] | None = None,
) -> KeyResult:
    """The explicit ``env_name`` first, then ``key_file``. With no ``env_name``,
    ``default_env`` supplies the key when no file is configured or the file cannot supply one;
    a valid configured file outranks this implicit default. ``reason`` names what to set when
    neither gives a key (names and paths only), and is ``""`` when ``env_name`` and ``key_file``
    are both unset (a keyless endpoint) unless ``default_env`` is given.

    ``environ`` asks the same question of ANOTHER environment (a lane's, before it starts):
    the variable is read from it and ``~`` is the operator's home it names, by the same rules."""
    name = env_name or default_env
    home = None if environ is None else _home_of(environ)
    from_env = _read_env(name, environ)
    if not key_file:
        if from_env or from_env.reason:
            return from_env
        if default_env:
            return KeyResult(reason=f"no API key: set ${name} in the environment")
        return KeyResult()
    if env_name and (from_env or from_env.reason):
        return from_env
    got = read_key_file(key_file, home)
    if got:
        return got
    if from_env or from_env.reason:
        return from_env
    return KeyResult(
        reason=f"no API key: ${name} is not set and {got.reason}" if name else got.reason
    )


def scrub(text: str, key: str) -> str:
    """``text`` with ``key`` replaced, plain or URL-quoted (any hex case); a server may echo it."""
    if not key:
        return text
    for form in {key, quote(key), quote(key, safe="")}:
        text = re.sub(
            re.escape(form), "[REDACTED:key]", text, flags=re.IGNORECASE if "%" in form else 0
        )
    return text


def kind_default_env(kind: str) -> str:
    """The variable a reviewer client uses when its configuration names none."""
    return getattr(CLIENTS.get(kind), "key_env", "")


def status(env_name: str, key_file: str = "", default_env: str = "") -> str:
    """One line for a listing: names and paths only, never a value. Decided by `resolve_key`,
    so a listing and a review cannot disagree."""
    got = resolve_key(env_name, key_file, default_env)
    if got:
        return "env var" if got.source == "env" else f"file {key_file}"
    if got.reason:
        return f"UNAVAILABLE: {got.reason}"
    if not env_name:
        return "keyless"
    return (
        'missing: set the configured env var or add api_key_file = "~/path/to/key" (mode 600) '
        "to the local reviewers file"
    )


def _tracked(root: Path, path: Path) -> bool:
    """Whether git tracks ``path`` (a force-added "local" file is shared, not local)."""
    return git.run(root, "ls-files", "--error-unmatch", "--", str(path), timeout=10).code == 0


def refuse_shared_key_files(root: Path, paths: tuple[Path, ...]) -> None:
    """Raise ValueError when a reviewers file that is NOT machine-local sets ``api_key_file``.

    A committed or shared config reaches every clone; a key path there points at another
    person's home and invites committing the secret's location. Only the git-ignored
    `.ddflow/local/` files may name one. Names the file and the reviewer, never a value."""
    local = (Path(root) / LOCAL_DIR).resolve()
    for path in paths:
        p = Path(path)
        if not layer_exists(p):  # on disk, or pending: a dry run judges what the write will
            continue
        if p.resolve().parent == local and not _tracked(root, p.resolve()):
            continue
        for n, raw in enumerate(read_toml(p).get("reviewer") or [], 1):
            if isinstance(raw, dict) and "api_key_file" in raw:
                who = raw.get("name") or raw.get("model") or f"#{n}"
                raise ValueError(
                    f"[[reviewer]] {who} in {p}: api_key_file is accepted only in the "
                    f"machine-local .ddflow/local/reviewers.toml, never in a committed or "
                    f"shared config"
                )


def key_hints(reviewers: list[object]) -> list[str]:
    """One line per enabled reviewer with neither its variable nor a readable key file:
    names and paths only. ``reviewers`` are `Reviewer` objects."""
    out = []
    for r in reviewers:
        if not getattr(r, "enabled", True) or getattr(r, "kind", "") == "command":
            continue
        st = status(
            getattr(r, "api_key_env", ""),
            getattr(r, "api_key_file", ""),
            kind_default_env(getattr(r, "kind", "")),
        )
        if st.startswith(("missing", "UNAVAILABLE")):
            out.append(f"reviewer {r.name}: {st}")  # type: ignore[attr-defined]
    return out
