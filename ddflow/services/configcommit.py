"""Put an approved settings change onto main at once (B7b797e6873; operator, Qffb91c0e9c).

An approved `ddflow config KEY VALUE` is written in the primary checkout, where the commit guard
refuses its commit, as no item covers the file. So it is committed here, by itself: the settings
file, and the `.gitattributes` lines that follow from it, and nothing else. Whether the operator
approved that is the caller's question (`api.setup.config_landing`).

The commit is made as the event log's is (`eventcommit`): written on top of HEAD, which moves only
while it still is that commit, without the project's hooks, signed where the project signs. What is
staged or changed in any other file stays as it is.

Ports and adapters: no new port. Git through `infra.worktree` and `adapters.git`, the files
through `infra.fsio` and `adapters.fsio`."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path

from ..adapters import git as G
from ..adapters.fsio import atomic_file
from ..config import Config
from ..config_sections._layers import layer_path
from ..infra import fsio
from ..infra import worktree as W
from ..infra.fsio import LockTimeout, file_lock
from . import eventcommit as EC
from . import shared_files as SF

SETTINGS = layer_path(Path()).as_posix()
ATTRIBUTES = ".gitattributes"
FILES = (SETTINGS, ATTRIBUTES)
#: The one kind of file the commit writes (`eventcommit._private_index`).
_PLAIN = "100644"


def applies(repo: Path, cfg: Config) -> bool:
    """Whether a settings change in the primary checkout ``repo`` can go onto main at all: ddflow
    lands on main itself here (no pull requests), and the settings file is in git already."""
    if cfg.flow.integration == "pr":
        return False
    return bool(_at_head(repo, SETTINGS))


def _at_head(repo: Path, rel: str) -> tuple[str, str] | None:
    """(mode, blob) of ``rel`` in HEAD; None when HEAD has no such file."""
    r = W.git(repo, "ls-tree", "HEAD", "--", rel)
    meta = r.out.partition("\t")[0].split() if r.ok else []
    return (meta[0], meta[2]) if meta else None


def _in_index(repo: Path, rel: str) -> tuple[str, str] | None:
    r = W.git(repo, "ls-files", "--stage", "--", rel)
    meta = r.out.partition("\t")[0].split() if r.ok else []
    return (meta[0], meta[1]) if meta else None


def _not_as_committed(repo: Path, rel: str) -> str:
    """What sets ``rel`` apart from HEAD, or "". Its content is compared, so a file that git was
    told not to look at is seen too."""
    head, at = _at_head(repo, rel), Path(repo) / rel
    if _in_index(repo, rel) != head:
        return f"{rel} has a staged change"
    if head is None:
        return f"{rel} is not in git yet" if at.exists() or at.is_symlink() else ""
    if at.is_symlink() or not at.is_file():
        return f"{rel} is not the plain file that git has"
    if head[0] != _PLAIN:
        return f"{rel} has the mode {head[0]} in git; only a plain file is committed here"
    # as it is on disk: that is what is committed, so a file git converts is not one for here
    raw = W.git(repo, "hash-object", "--no-filters", "--", str(at.absolute()))
    if not raw.ok:
        return f"git could not read {rel}: {raw.err[-200:]}"
    if raw.out.strip() == head[1]:
        same = W.git(repo, "diff", "--quiet", "--no-ext-diff", "--", rel).ok  # its mode too
        return "" if same else f"{rel} has another uncommitted change (its mode)"
    kept = W.git(repo, "hash-object", f"--path={rel}", "--", str(at.absolute()))
    if kept.ok and kept.out.strip() == head[1]:
        return f"{rel} is converted by git (line ends or a filter), which this commit does not do"
    return f"{rel} has another uncommitted change"


def problem(repo: Path) -> str:
    """Why nothing can be put onto main from ``repo`` now, or ""."""
    why = EC._off_default(repo) or EC._busy(repo)
    return "; ".join(filter(None, [why, *(_not_as_committed(repo, rel) for rel in FILES)]))


def attribute_lines(repo: Path, settings: str) -> list[str]:
    """The lines `.gitattributes` gets once the settings file says ``settings``, worked out in a
    scratch copy: nothing is written here. The write itself is compared with them (`api`)."""
    with fsio.TemporaryDirectory(prefix="ddflow-settings-") as tmp:
        scratch = Path(tmp)
        G.init_repo(scratch)
        (scratch / ".ddflow").mkdir()
        fsio.write_in_place(scratch / SETTINGS, settings)
        if (Path(repo) / ATTRIBUTES).is_file():
            (scratch / ATTRIBUTES).write_bytes((Path(repo) / ATTRIBUTES).read_bytes())
        return SF.sync_attributes(scratch)


@contextlib.contextmanager
def turn(repo: Path, wait_s: float) -> Iterator[str]:
    """Hold the checkout while the change is written and committed, so that no merge and no
    event-log commit of ddflow's runs in between; yields why it cannot be had, or ""."""
    held = contextlib.ExitStack()
    why = ""
    try:
        held.enter_context(W.merge_lock(repo, wait_s))
        git_dir = W.git(repo, "rev-parse", "--absolute-git-dir")
        if not git_dir.ok:
            why = "not a git repository"
        else:
            lock = Path(git_dir.out.strip()) / "ddflow-eventcommit.lock"
            held.enter_context(file_lock(lock, wait_s))
    except W.LockUnknown as exc:
        why = str(exc)
    except LockTimeout:
        why = f"another merge or commit of ddflow ran in this checkout for over {wait_s:g}s"
    with held:
        yield why


def before(repo: Path) -> dict[str, bytes | None]:
    """The two files as they are, for `put_back`."""
    return {
        rel: (Path(repo) / rel).read_bytes() if (Path(repo) / rel).is_file() else None
        for rel in FILES
    }


def put_back(repo: Path, was: dict[str, bytes | None], wrote: dict[str, bytes | None]) -> str:
    """Undo a change that is not on main: each file gets its content back, "" or what could not be
    done. A file that no longer holds what was ``wrote`` was changed by another hand and stays."""
    left = []
    for rel, content in was.items():
        at, now = Path(repo) / rel, before(repo)[rel]
        if now == content:
            continue
        if now != wrote.get(rel):
            left.append(f"{rel} was changed meanwhile and is left as it is")
            continue
        try:
            if content is None:
                at.unlink()
            else:
                with atomic_file(at) as out:
                    out.write(content)
        except OSError as exc:
            left.append(f"{rel} could not be put back: {exc}")
    return "; ".join(left)


def _holds(repo: Path, taken: dict[str, bytes]) -> bool:
    """Whether HEAD has exactly the contents ``taken``."""
    for rel, data in taken.items():
        blob, head = (
            W.git(repo, "hash-object", "--stdin", input=data),
            _at_head(repo, rel),
        )
        if not blob.ok or head is None or head[1] != blob.out.strip():
            return False
    return True


def commit(
    repo: Path, message: str, since: str, was: dict[str, bytes | None]
) -> tuple[str, str, str]:
    """Commit what of the two files is not as it ``was``, on top of HEAD: (the commit, why not, a
    note). ``since`` is
    HEAD as it was when they were found unchanged: a commit made after it that touches one of them
    is never laid over. Inside `turn` only."""
    git_dir = W.git(repo, "rev-parse", "--absolute-git-dir")
    if not git_dir.ok:
        return "", "not a git repository", ""
    now = before(repo)
    taken = {rel: data for rel, data in now.items() if data is not None and data != was.get(rel)}
    if not taken:
        return "", "nothing was changed: the setting says this already", ""
    index = Path(git_dir.out.strip()) / "ddflow-settings.index"
    try:
        note, why = EC._commit_on_head(repo, taken, index, message, since)
    finally:
        index.unlink(missing_ok=True)
    if why and not _holds(repo, taken):  # git may move HEAD and then not say so
        return "", why, ""
    made = W.rev(repo, "HEAD")
    late = EC._update_shared_index(repo, taken)
    return made, "", "; ".join(filter(None, [note, late]))
