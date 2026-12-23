"""A lane's own login, passed through READ-ONLY from the operator's home (AA-lane-native-auth).

A generic lane runs with a private HOME (``lane_headless``) and ``[lanes].pass_env`` drops the
rest, so until now only an API-key route (a key by its env NAME) or a keyless LAN route could
authenticate a lane: a claude lane could not use the operator's Claude login. Decision
D-any-to-any-answers-2026-11-26 (the operator, verbatim in AA-lane-native-auth's body): per agent,
READ-ONLY login pass-through into the lane's private home, each agent enabled by an explicit
operator consent recorded for THAT agent; never blanket, never writing the real home, revocable,
and ``doctor`` lists them. API-key routes by env name stay.

What is passed, and how:

* the files: ``[lanes].auth``, a table ``harness -> [path, ...]`` (``~/`` paths under the real
  home). The knob is OPERATOR-ONLY: a committed project file cannot set it, so a cloned project
  cannot make ddflow read a credential;
* the consent: a person's ``approval.granted`` under ``lane-auth:<harness>`` at the digest of
  that harness's file list (``ddflow lanes approve auth:<harness>``; refused under an agent
  identity). A changed list is not consented; ``ddflow lanes approve revoke-auth:<harness>``
  records a revocation the same way (the LATEST grant decides);
* the copy: each file is READ from the real home and written as a 0400 copy at the same relative
  path inside the lane's private home. Nothing is ever written to the real home. The copies are
  listed in the lane's private manifest and ``remove`` deletes them with the lane;
* the record: the launch note and ``doctor`` name the files, never their contents.

Ports and adapters: the consent is the ``approval`` primitive (no new event kind); the file list
is a ``Config`` knob (the layered config is the port); the login copies are written and removed
through ``adapters/fsio_beneath`` (``write_beneath``/``unlink_beneath``: directory fds opened
with O_NOFOLLOW, so no symlink below the lane's home is ever followed, AA-lane-auth-fd-writes);
the manifest goes through ``infra.fsio.atomic_write``; the operator's home comes from the
``adapters.env`` port in ``prepare``, and this module takes it as an argument, so tests pass a
fake home. The source files are READ with ``pathlib``.

A lane whose template says ``auth = "harness_login"`` launches only when all of this holds; the
refusal names the call that fixes it. The template field is the harness-agnostic part; which
harness may use it is the operator's consent, one harness at a time.
"""

from __future__ import annotations

import errno
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters import fsio_beneath as FB
from ...core.digest import content_digest
from ...infra import fsio
from .. import approval
from ..approvals.canon import Canon

#: The approval subject of a harness's login pass-through.
PREFIX = "lane-auth:"
#: The digest a revocation records: no file list ever hashes to it.
REVOKED = "revoked"
#: The CLI/MCP names `lanes approve` takes for a consent and its revocation.
GRANT_NAME = "auth:"
REVOKE_NAME = "revoke-auth:"
#: The template's ``auth`` values: a model-catalog route (default) or the harness's own login.
ROUTE = "route"
HARNESS_LOGIN = "harness_login"
AUTH_MODES = (ROUTE, HARNESS_LOGIN)
#: The manifest of copies, inside the lane's private files.
MANIFEST = "auth-files.json"
#: Permission bits of a copy: read-only for the lane's user.
COPY_MODE = 0o400


class AuthError(ValueError):
    """The pass-through cannot be prepared (no list, no consent, a file that cannot be read)."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    why: str
    by: str = ""


def subject(harness: str) -> str:
    return PREFIX + harness


def files_for(table: Mapping[str, Any], harness: str) -> tuple[str, ...]:
    """The operator's file list for ``harness`` from ``[lanes].auth`` (``()`` when none)."""
    got = table.get(harness) if isinstance(table, Mapping) else None
    if not isinstance(got, list | tuple):
        return ()
    return tuple(str(p) for p in got if isinstance(p, str) and p)


def digest(harness: str, files: Iterable[str]) -> str:
    """What a consent is bound to: the harness and its sorted file list."""
    body = json.dumps({"harness": harness, "files": sorted(files)}, separators=(",", ":"))
    return content_digest(body, "sha256", length=16)


def how(harness: str) -> str:
    return (
        f"a PERSON consents with `ddflow lanes approve {GRANT_NAME}{harness}` (it records the "
        f"current [lanes].auth.{harness} list; an agent never consents)"
    )


def consent(state: Any, harness: str, files: Iterable[str]) -> Verdict:
    """Is the pass-through of ``files`` for ``harness`` consented NOW? The latest person-made
    grant under ``lane-auth:<harness>`` decides: a revocation, or a grant of another list, is no."""
    files = tuple(files)
    if not files:
        return Verdict(False, f"no files in [lanes].auth.{harness} (set it in the local layer)")
    rows = [r for r in getattr(state, "approvals", {}).get(subject(harness), []) if r.get("human")]
    if not rows:
        return Verdict(False, f"the {harness} login pass-through has no consent: {how(harness)}")
    last = rows[-1]
    if last.get("digest") == REVOKED:
        return Verdict(
            False,
            f"the {harness} login pass-through was revoked by {last.get('user', '?')}: {how(harness)}",
        )
    if last.get("digest") != digest(harness, files):
        return Verdict(
            False,
            f"[lanes].auth.{harness} changed since {last.get('user', '?')} consented: {how(harness)}",
        )
    return Verdict(
        True,
        f"{harness} login pass-through consented by {last.get('user', '?')}",
        last.get("user", ""),
    )


#: The gated verbs an agent spends a person's approval on (`approvals/sites`): consenting to a
#: harness's login files, and withdrawing that consent.
VERB_CONSENT = "lanes.auth_consent"
VERB_REVOKE = "lanes.auth_revoke"


def canon(agent: str, harness: str, files: Iterable[str], *, revoking: bool = False) -> Canon:
    """The canonical command of consenting to (or revoking) ``harness``'s login pass-through:
    the request names the EXACT files, and the state is their digest, so an approval of one
    list cannot be spent after `[lanes].auth` changed."""
    files = tuple(sorted(files))
    if revoking:
        return Canon(verb=VERB_REVOKE, agent=agent, target=harness, state=REVOKED)
    return Canon(
        verb=VERB_CONSENT,
        agent=agent,
        target=harness,  # a harness is no queue item: `item` stays empty
        args={
            "files": ", ".join(files) or "(none)",
            "access": "read-only copies in the lane's private home",
        },
        state=digest(harness, files),
    )


def grant(
    log: Any,
    harness: str,
    files: Iterable[str],
    *,
    requested_agent: str = "",
    proxy: dict[str, Any] | None = None,
    note: str = "",
) -> approval.Approval:
    """A PERSON consents to ``files`` for ``harness`` (refused under an agent identity, unless
    it carries ``proxy``: the stamp of the person's approval of exactly these files). ``note``
    is the caller's reason, kept after what was consented to."""
    files = tuple(files)
    if not files:
        raise approval.ApprovalRefused(
            f"[lanes].auth.{harness} lists no file: set it in the local layer first "
            f"(`ddflow config --set lanes.auth.{harness} ... --local`)"
        )
    note = _noted(f"read-only login pass-through for {harness}: {', '.join(sorted(files))}", note)
    return approval.grant(
        log,
        subject(harness),
        digest(harness, files),
        note=note,
        requested_agent=requested_agent,
        proxy=proxy,
    )


def revoke(
    log: Any,
    harness: str,
    *,
    requested_agent: str = "",
    proxy: dict[str, Any] | None = None,
    note: str = "",
) -> approval.Approval:
    """A PERSON withdraws the consent for ``harness`` (refused under an agent identity, unless
    it carries ``proxy``, the stamp of the person's approval of the withdrawal)."""
    note = _noted(f"read-only login pass-through for {harness}: revoked", note)
    return approval.grant(
        log, subject(harness), REVOKED, note=note, requested_agent=requested_agent, proxy=proxy
    )


def _noted(what: str, why: str) -> str:
    """The approval's note: what it is, then the caller's reason when one was given."""
    return f"{what} -- {why.strip()}" if why.strip() else what


def _lexical(p: Path) -> Path:
    """``p`` with ``.`` and ``..`` collapsed by name (nothing resolved)."""
    parts: list[str] = []
    for part in p.parts[1:]:
        if part == "..":
            if parts:
                parts.pop()
        elif part != ".":
            parts.append(part)
    return Path(p.anchor, *parts)


def _source(path: str, real_home: Path) -> tuple[Path, Path]:
    """``(the file in the real home, its path relative to that home)``. Refused unless BOTH the
    path as written and the file it resolves to (through any symlink) are under the home: a
    symlink inside the home cannot hand a lane a file from outside it."""
    p = Path(path)
    if path == "~" or path.startswith("~/"):
        p = real_home / path[2:]
    if not p.is_absolute():
        raise AuthError(f"{path}: give a path under the home (`~/...` or absolute)")
    full = _lexical(p)
    try:
        rel = full.relative_to(_lexical(real_home))
        full.resolve().relative_to(real_home.resolve())
    except ValueError:
        raise AuthError(
            f"{path}: not under the home {real_home}, so it has no place in a lane's home"
        ) from None
    if not rel.parts:
        raise AuthError(f"{path}: not a file under the home")
    return full, rel


def _inside(home: Path, rel: Path) -> Path:
    """``home / rel`` when no existing component below ``home`` is a symlink (the lane's agent
    owns its home between launches and could point one at the real home); else ``AuthError``.

    The writes and removals themselves go through directory fds opened with O_NOFOLLOW
    (``adapters/fsio_beneath``, AA-lane-auth-fd-writes), so a component that turns into a
    symlink after this check is refused there, never followed; this check names the problem
    early. Defence in depth: the agent runs as the operator's user.
    """
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise AuthError(f"{rel}: not a path inside the lane's home")
    cur = home
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise AuthError(f"{rel}: {cur.relative_to(home)} in the lane's home is a symlink")
    return home / rel


def _check_private(home: Path, private_dir: Path) -> None:
    """The manifest's directory must be a real directory beneath the lane's home: no component
    from the home down to it (itself included) may be a symlink; else ``AuthError``."""
    try:
        rel = _lexical(Path(private_dir).absolute()).relative_to(_lexical(Path(home).absolute()))
    except ValueError:
        raise AuthError(
            f"{private_dir}: the lane's private files are not inside its home"
        ) from None
    cur = Path(home)
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise AuthError(f"{cur}: a symlink where the lane's private files belong")


def _read_manifest(private_dir: Path) -> list[str]:
    """The copies an earlier launch recorded (``[]`` when none was recorded). A manifest that
    exists but cannot be read is ``AuthError``: treating it as empty would orphan its copies."""
    manifest = Path(private_dir) / MANIFEST
    if manifest.is_symlink():  # dangling or not: never followed, never read as "no copies"
        raise AuthError(f"{manifest} is a symlink; remove the lane's home")
    if not manifest.exists():
        return []
    try:
        got = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise AuthError(f"{manifest} cannot be read ({e}); remove the lane's home") from None
    if not isinstance(got, list):
        raise AuthError(f"{manifest} is not a list of copies; remove the lane's home")
    return [str(x) for x in got]


def _record(private_dir: Path, names: list[str]) -> None:
    try:
        private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fsio.atomic_write(private_dir / MANIFEST, json.dumps(names) + "\n", mode=0o600)
    except OSError as e:
        raise AuthError(
            f"{private_dir / MANIFEST}: cannot be written ({e.strerror or e})"
        ) from None


def _check_home(home: Path, real_home: Path) -> None:
    """The lane's home must be a real directory of its own: not a symlink, not the real home
    and not one of its ancestors (a copy must never land on the file it copies)."""
    if home.is_symlink():
        raise AuthError(f"the lane's home {home} is a symlink: nothing is copied into it")
    h, r = home.resolve(), real_home.resolve()
    if h == r or h in r.parents:
        raise AuthError("the lane's home is the real home or above it: nothing is copied into it")


def _write_copy(home: Path, rel: Path, dst: Path, src: Path, data: bytes) -> None:
    """Write one 0400 copy at ``home``/``rel`` through directory fds opened with O_NOFOLLOW
    (``fsio_beneath.write_beneath``): no symlink below the lane's home is followed, not even one that
    appears after the checks (AA-lane-auth-fd-writes). A stale entry is replaced as an entry,
    a directory there or the operator's own file (same inode) is refused. Every filesystem
    error is an ``AuthError`` naming the copy, never its contents."""
    del dst  # the path form is only the caller's; the write goes through fds
    try:
        FB.write_beneath(home, rel, data, mode=COPY_MODE, refuse_same=src.stat())
    except IsADirectoryError:
        raise AuthError(f"{rel}: a directory is in the copy's place in the lane's home") from None
    except FileExistsError:
        raise AuthError(f"{rel}: the copy's place is the operator's own file") from None
    except OSError as e:
        raise AuthError(f"{rel}: the copy cannot be written ({e.strerror or e})") from None


def _moved(rel: Path, moved: Mapping[str, str] | None) -> Path:
    """``rel`` under its new directory when it is inside one the agent's home variable moves."""
    for old, new in (moved or {}).items():
        if rel.is_relative_to(old):
            return Path(new) / rel.relative_to(old)
    return rel


def place(
    home: Path,
    private_dir: Path,
    files: Iterable[str],
    real_home: Path,
    moved: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Copy each file READ-ONLY (0400) from ``real_home`` to the same relative path under the
    lane's ``home``. The copies of an earlier launch go first (a shrunk list leaves none behind),
    and each copy is in the manifest BEFORE it is written, so a failure half-way leaves nothing
    ``remove`` cannot find. ``moved`` maps a directory of the real home to the one in the lane's
    home where the agent looks for it (a redirected agent home). Reads the real home only; raises ``AuthError`` naming the file, never
    its contents."""
    home, real_home = Path(home), Path(real_home)
    _check_home(home, real_home)
    _check_private(home, Path(private_dir))
    remove(home, private_dir)
    placed: list[str] = []
    for path in files:
        src, rel = _source(path, real_home)
        rel = _moved(rel, moved)
        if not src.is_file():
            raise AuthError(f"{path}: no such file")
        try:
            data = src.read_bytes()
        except OSError as e:
            raise AuthError(f"{path}: cannot be read ({e.strerror or e})") from None
        dst = _inside(home, rel)
        placed.append(str(rel))
        _record(private_dir, placed)
        _write_copy(home, rel, dst, src, data)
    return tuple(placed)


def remove(home: Path, private_dir: Path) -> int:
    """Delete the copies the manifest lists, inside ``home`` only: an entry under a symlinked
    directory is skipped, a symlink in a copy's place is unlinked itself (never followed).
    Returns how many files went; a copy or manifest that cannot be deleted is ``AuthError``
    (the manifest then stays, the record of what is left)."""
    home = Path(home)
    _check_private(home, Path(private_dir))
    gone = 0
    skipped: list[str] = []
    for name in _read_manifest(private_dir):
        try:
            p = _inside(home, Path(name))
        except AuthError:
            skipped.append(name)  # never followed; kept on the record below
            continue
        del p
        try:  # through fds with O_NOFOLLOW: a directory swapped for a symlink is never followed
            if FB.unlink_beneath(home, Path(name)):
                gone += 1
        except (
            FB.NotRemoved
        ) as e:  # a directory, socket or FIFO in a copy's place: kept on the record
            if e.quarantined_in:
                rel_p = Path(name)
                skipped.append(str(rel_p.with_name(e.quarantined_in) / rel_p.name))
            else:
                skipped.append(name)
        except OSError as e:
            if e.errno in (errno.ELOOP, errno.ENOTDIR):  # a component became a symlink
                skipped.append(name)
                continue
            raise AuthError(f"{name}: the copy cannot be removed ({e.strerror or e})") from None
    if skipped:
        _record(Path(private_dir), skipped)
        raise AuthError(
            f"copies under a symlinked directory or replaced by a directory were not removed: {', '.join(skipped)}"
        )
    manifest = Path(private_dir) / MANIFEST
    try:
        if manifest.is_file():
            manifest.unlink()
    except OSError as e:
        raise AuthError(
            f"{manifest}: the copies are gone but it cannot be removed ({e.strerror or e})"
        ) from None
    return gone


def note(harness: str, placed: Iterable[str]) -> str:
    """The launch note: the files by name, never their contents."""
    return f"login pass-through ({harness}, read-only copies): {', '.join(placed)}"


def doctor_notes(table: Mapping[str, Any], state: Any) -> list[str]:
    """One line per harness with a file list or a consent: what is passed and whether a person
    consented to exactly that list (r-consent-outward: the operator sees every pass-through)."""
    harnesses = set(table) if isinstance(table, Mapping) else set()
    for subj in getattr(state, "approvals", {}):
        if subj.startswith(PREFIX):
            harnesses.add(subj[len(PREFIX) :])
    out = []
    for h in sorted(harnesses):
        files = files_for(table, h)
        v = consent(state, h, files)
        listed = ", ".join(files) or "no files"
        state_word = "CONSENTED" if v.ok else "NOT consented"
        out.append(f"lane login pass-through {h}: {state_word} ({listed}): {v.why}")
    return out
