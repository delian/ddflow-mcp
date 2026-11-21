"""An MCP server that is older than the ddflow code on disk (bug B57502a8f4d).

A stdio server is a long-lived process: it holds the modules it imported when it started,
and imports others LATER (lazily, inside functions). After the code changed on disk (main
moved under a primary-checkout server, or a package was replaced) a lazy import then meets a
mixed old/new module set: `cannot import name CI_SUITE_SCOPES from ddflow.config_sections.ci`,
an unknown-knob refusal from a stale config section. `ddflow_merge` answered such an error
AFTER the merge had landed, so the caller was told a landed merge had failed.

`mcp_upgrade` covers a NEWER VERSION (an upgrade stamp). This covers the other half: the code
changed with no version change. The server remembers, once at start, what its package's python
files looked like (path, mtime, size; bounded) and compares on demand, also counting any file
modified after the process began loading code (`_LOADED_NS`) as changed:

* a successful call carries one note, once (checked at most every `[mcp].stale_check_every_s`,
  and never when `[mcp].on_upgrade` is `off`);
* a failed call (any import, attribute or unexpected error, on a stale server) is answered with
  the one fix, restart the server, and says the call may already have taken effect (a merge:
  `git log main`, `ddflow show <item>`); an argument error just gets the note appended (an
  unknown knob from a stale config section is not the caller's typo).

Derived, not stored (r-derive-dont-store): the only state is the start-time file map in this
process; nothing is written. Unarmed (a bare `Server` in a test, no `serve`) it says nothing.
The scan skips what it cannot stat (an OSError), so nothing here raises: a courtesy never turns
a call into an error.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from . import mcp_upgrade as _upgrade

#: At most this many python files are looked at (the package has ~1.5k): a bound, never a quota.
MAX_FILES = 5000
#: Changed files named in a message; the rest is a count.
SHOWN = 4
#: How long a look waits for a background start snapshot that is not finished yet.
WAIT_S = 5.0

_FileMap = dict[str, tuple[int, int]]
_START: dict[str, Any] = {}
#: When this module was imported, i.e. (to within the rest of the start-up) when the process began
#: loading ddflow code. A file modified after it is newer than what the process loaded, whatever
#: the start-time snapshot says: that closes the window between the imports and the snapshot (and
#: a snapshot taken on a thread that scanned a file already replaced).
_LOADED_NS = time.time_ns()


def package_root() -> Path:
    """The `ddflow` package directory this process imports its code from."""
    return Path(__file__).resolve().parent.parent


def scan(root: Path, limit: int = MAX_FILES) -> _FileMap:
    """`{path relative to root: (mtime_ns, size)}` of the python files under `root`, at most
    `limit` of them. One directory walk and one stat per file (~10 ms for this package)."""
    found: _FileMap = {}
    stack = [str(root)]
    while stack and len(found) < limit:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name != "__pycache__":
                            stack.append(entry.path)
                    elif entry.name.endswith(".py") and len(found) < limit:
                        try:
                            st = entry.stat()
                        except OSError:
                            continue  # one file vanishing mid-walk: only it is skipped
                        found[os.path.relpath(entry.path, root)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue  # an unreadable directory: skipped whole
    return found


def arm(
    root: Path | None = None, *, background: bool = False, loaded_ns: int | None = None
) -> None:
    """Remember what the code looks like NOW (the server's start). Idempotent; never raises.

    `background`: take the snapshot on a daemon thread, so the handshake is not delayed by it
    (`changed` waits for it, at most `WAIT_S`, and then says nothing)."""
    if _START:
        return
    where = Path(root) if root else package_root()
    done = threading.Event()
    _START.update(
        root=where, files={}, done=done, loaded=_LOADED_NS if loaded_ns is None else loaded_ns
    )

    def take() -> None:
        _START["files"] = scan(where)
        done.set()

    if background:
        threading.Thread(target=take, name="ddflow-codeskew", daemon=True).start()
    else:
        take()


def changed() -> list[str]:
    """The python files added, removed or modified since `arm`, sorted; [] when unarmed."""
    if not _START or not _START["done"].wait(WAIT_S):
        return []
    now = scan(_START["root"])
    before: _FileMap = _START["files"]
    loaded: int = _START["loaded"]
    return sorted(
        k
        for k in before.keys() | now.keys()
        if before.get(k) != now.get(k) or (k in now and now[k][0] > loaded)
    )


def _what(files: list[str]) -> str:
    named = ", ".join(files[:SHOWN])
    more = f", +{len(files) - SHOWN} more" if len(files) > SHOWN else ""
    return f"{len(files)} of its python file(s) changed since it started ({named}{more})"


def note(files: list[str]) -> str:
    return (
        f"note: this ddflow MCP server is older than the code on disk: {_what(files)}. A lazy "
        "import or an old config section can then fail in confusing ways: restart the server "
        "(reconnect the MCP server in your client; Claude Code: /mcp, pick ddflow, Reconnect)."
    )


def footer(srv, fallback_every_s: float = 60.0) -> str:
    """The periodic check after a successful call: the note once, per connection."""
    if srv._code_said or not _START:
        return ""
    mode, every = _upgrade.settings(srv.repo, fallback_every_s)
    now = time.monotonic()  # not the wall clock: a clock stepped back must not mute the note
    if mode == "off" or now - srv._code_checked_at < every:
        return ""
    srv._code_checked_at = now
    if not (files := changed()):
        return ""
    srv._code_said = True
    return note(files)


def _landed(name: str, args: dict[str, Any]) -> str:
    if name == "ddflow_merge":
        item = args.get("id") or "<item>"
        return (
            " The merge may already have landed (the failing import can come after it): check "
            f"`git log main` and `ddflow show {item}` before retrying; do not assume it failed."
        )
    return (
        " The call may already have taken effect before it failed: read the state "
        "(`ddflow show <item>`, `git log`) before retrying."
    )


def refusal(name: str, args: dict[str, Any], exc: Exception) -> dict[str, Any] | None:
    """The tool result for a failure a stale server explains, else None (show it as it is).

    Unthrottled: it runs only on a failure, which is rare."""
    if not (files := changed()):
        return None
    body = (
        f"REFUSED: {name} failed with {type(exc).__name__}: {exc}. This MCP server is older than "
        f"the ddflow code on disk ({_what(files)}), so a lazy import met a mixed old/new module "
        "set: the server is stale, not your call and not the project."
        f"{_landed(name, args)} To fix it, restart the MCP server: reconnect it in your client "
        "(Claude Code: /mcp, pick ddflow, Reconnect), then retry."
    )
    meta = {"exit": 3, "restart_required": True, "changed_files": len(files)}
    return {"content": [{"type": "text", "text": body}], "isError": False, "_meta": meta}


def append_note(result: dict[str, Any]) -> dict[str, Any]:
    """`result` with the stale-server note added when the server is stale (an argument error
    that a stale config section could have caused)."""
    if files := changed():
        result["content"].append({"type": "text", "text": note(files)})
    return result
