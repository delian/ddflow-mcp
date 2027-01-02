"""Put an approved settings change onto main at once (B7b797e6873; operator, Qffb91c0e9c).

An approved `ddflow config KEY VALUE` is written in the primary checkout, where the commit guard
refuses its commit, as no item covers the file. So it is committed here, by itself: the settings
file, and the `.gitattributes` lines that follow from it, and nothing else. `land` does it for an
answer the operator gave themselves (`not_the_operators`); the approval is checked and used by the caller.

The commit is made as the event log's is (`eventcommit`): written on top of HEAD, which moves only
while it still is that commit, without the project's hooks, signed where the project signs. What is
staged or changed in any other file stays as it is.

Ports and adapters: no new port. Git through `infra.worktree` and `adapters.git`, the files
through `infra.fsio` and `adapters.fsio`."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...adapters import git as G
from ...adapters.fsio import atomic_file
from ...adapters.toml import DEFAULT as TOML
from ...config import Config
from ...config_sections._layers import layer_path
from ...core import outcome as O
from ...infra import fsio
from ...infra import worktree as W
from ...infra.fsio import LockTimeout, file_lock
from .. import eventcommit as EC
from .. import shared_files as SF
from ..approvals import config_record as CR

SETTINGS = layer_path(Path()).as_posix()
ATTRIBUTES = ".gitattributes"
FILES = (SETTINGS, ATTRIBUTES)
#: The one kind of file the commit writes (`eventcommit._private_index`).
_PLAIN = "100644"
#: What a request or a commit message shows of a value.
_SHOWN = 160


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


# -- the operator's answer, used for one such commit --------------------------------


def _cut(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _SHOWN else f"{flat[: _SHOWN - 3]}..."


@dataclass(frozen=True)
class Plan:
    """What the operator is asked for, and what the landing then must be."""

    key: str
    literal: str  #: the new value as the file will spell it
    old: str  #: what the file says now
    branch: str
    attributes: tuple[str, ...] = ()  #: the lines `.gitattributes` gets with it
    result: str = ""  #: the settings file with the change

    def args(self) -> dict[str, str]:
        """What the approval is bound to, beside the key, the value and the layer."""
        said = {"committed_to": self.branch}
        if self.attributes:
            said["gitattributes"] = "; ".join(self.attributes)
        return said

    def evidence(self) -> list[str]:
        """What the request says of it."""
        return [
            f"  effect  : committed to {self.branch} at once, as a commit of its own: "
            + "no item, no review, no test run",
            f"  now     : {_cut(self.old)} -> {_cut(self.literal)}",
            *(f"  also in that commit: .gitattributes gets `{line}`" for line in self.attributes),
        ]

    def message(self, approval: str) -> str:
        return f"config: {self.key} = {_cut(self.literal)} (operator approval {approval})"


def _said(settings: str, key: str) -> str:
    """What the settings file says of ``key``."""
    at: Any = TOML.loads(settings)
    for part in key.split("."):
        if not isinstance(at, dict) or part not in at:
            return "not set (the default holds)"
        at = at[part]
    return str(at)


def plan(repo: Path, key: str, literal: str, result: str) -> Plan | str:
    """The change as it would land, ``result`` being the settings file with it; or why it cannot
    be: asked before the operator is, and again before the approval is used."""
    if why := problem(repo):
        return why
    now = (Path(repo) / SETTINGS).read_text(encoding="utf-8")
    if now == result:
        return f"{key} is {_cut(literal)} already: there is nothing to approve"
    return Plan(
        key=key,
        literal=literal,
        old=_said(now, key),
        branch=W.default_branch(repo),
        attributes=tuple(attribute_lines(repo, result)),
        result=result,
    )


def not_the_operators(row: dict[str, Any] | None) -> str:
    """Why the approval ``row`` is not the operator's own answer, or "". A standing rule approves
    nothing that lands unreviewed."""
    if row and (row.get("policy") or row.get("via") == "policy"):
        return (
            f"{row['id']} was answered by a standing rule, and a setting goes onto main only on the "
            "operator's own answer: ask with `--approval request`"
        )
    return ""


@dataclass
class Spent:
    """What using the approval gave: ``refused``, or the stamp and the use to give back."""

    refused: O.Outcome | None = None
    stamp: dict[str, Any] | None = None
    use: str = ""


def _undo(repo: Path, was: dict[str, bytes | None]) -> str:
    """Put both files back, and the record of where the settings came from with them."""
    wrote = before(repo)
    left = put_back(repo, was, wrote)
    old, new = was[SETTINGS], wrote[SETTINGS]
    back = before(repo)[SETTINGS] == old  # whatever became of the other file
    if back and old is not None and new is not None and old != new:
        path = Path(repo) / SETTINGS
        then, now, _own = CR.states(repo, path, new.decode("utf-8"), old.decode("utf-8"))
        CR.wrote(repo, then, now, ())
    return left


def _by_another_hand(asked: Plan) -> O.Outcome:
    """Somebody saved the file between the look and the write, so it holds their change beside the
    approved one. Neither is thrown away, and neither goes onto main."""
    return O.failed(
        "config",
        f"{asked.key} is set, and not committed: {SETTINGS} was changed by another hand in the "
        "same moment and now holds that change too. Look at it with `git diff`, and commit both or "
        "take one back",
        key=asked.key,
        rows=[],
        text="",
    )


def land(
    repo: Path,
    cfg: Config,
    asked: Plan,
    approval: str,
    *,
    again: Callable[[], Plan | str],
    spend: Callable[[], Spent],
    write: Callable[[dict[str, Any]], O.Outcome],
    give_back: Callable[[str, str], Any],
) -> O.Outcome:
    """Use ``approval``, write the setting and commit it, while no other lane merges or commits
    here. ``again`` works the plan out anew, ``spend`` uses the approval, ``write`` writes the
    setting, ``give_back`` (the use, why) returns one that led to nothing."""

    def no(why: str, left: str = "") -> O.Outcome:
        state = f"The change is not on main, but still in the files: {left}" if left else ""
        return O.refused(
            "config",
            f"refusing: {why}. {state or 'Nothing was written'}, and {approval} is unused",
            key=asked.key,
            rows=[],
            text="",
        )

    with turn(repo, cfg.worktree.merge_wait_s) as busy:
        if busy:
            return no(busy)
        fresh = again()
        if isinstance(fresh, str):
            return no(fresh)
        if fresh.args() != asked.args():
            return no("what goes into the commit changed since it was worked out: ask again")
        since, was = W.rev(repo, "HEAD"), before(repo)
        spent = spend()
        if spent.refused is not None:
            return spent.refused
        made = why = note = ""
        try:
            done = write(spent.stamp or {})
            if done:
                added = tuple(done.data.get("gitattributes_added") or ())
                if before(repo)[SETTINGS] != fresh.result.encode("utf-8"):
                    return _by_another_hand(asked)
                if sorted(added) != sorted(asked.attributes):
                    why = ".gitattributes would get other lines than the request showed"
                else:
                    made, why, note = commit(repo, asked.message(approval), since, was)
        except BaseException:
            _undo(repo, was)
            give_back(spent.use, "the change could not be written or committed")
            raise
        if done and made:
            said = f"\n  committed to {asked.branch} as {made[:12]}, this change alone"
            said += f"\n  {note}" if note else ""
            text = f"{done.data.get('text', '')}{said}"
            new = {"committed": made, "commit_note": said, "text": text}
            return replace(done, data={**done.data, **new})
        left = _undo(repo, was)
        give_back(spent.use, why or "the setting was not written")
        if not done:
            return done
        return no(why, left)
