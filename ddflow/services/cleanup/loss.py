"""What one worktree holds, measured and changed by nothing (CLN-force-any-worktree).

`assess` is the first half of `cleanup --force`: what the first call prints (`Loss.lines`),
what no force overrides (`Loss.blockers`: a live lease, a live process, a worktree nested
inside) and who may force (`Loss.verdict`). It is read from git, the leases and the process
table, and it is a REPORT: the forced removal moves the whole directory (`salvage.move`), so
nothing a measurement here cannot see is lost by it, and the rule for who may force does not
depend on it either (an agent needs the operator for every tree of an unfinished item). It
imports nothing from the rest of the package but `model`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import proc, procscan
from ...core.digest import content_digest
from ...infra import worktree as W
from .model import _key, _Protected

#: A verdict: nothing is held back / an agent may force / the operator approves / nobody may.
CLEAN, FORCE, APPROVAL, REFUSED = "clean", "force", "approval", "refused"
#: The most names one line of the report spells out; the rest are counted.
_SHOWN = 8
#: Git's own marks of an operation left unfinished, by the file or directory it leaves.
_IN_PROGRESS = (
    ("rebase-merge", "rebase"),
    ("rebase-apply", "rebase"),
    ("MERGE_HEAD", "merge"),
    ("CHERRY_PICK_HEAD", "cherry-pick"),
    ("REVERT_HEAD", "revert"),
    ("BISECT_LOG", "bisect"),
)


@dataclass
class Loss:
    """One worktree and everything its removal would take with it."""

    name: str
    path: str
    branch: str = ""
    base: str = ""
    item: str = ""
    item_state: str = ""
    #: The item is done, abandoned or removed from the queue: nobody is expected back.
    finished: bool = False
    registered: bool = True
    readable: bool = True
    unreadable_why: str = ""
    head: str = ""
    detached: bool = False
    uncommitted: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    #: Commits not on the base; -1 when git could not count them (never read as zero).
    unmerged: int = 0
    in_progress: str = ""
    submodules: list[str] = field(default_factory=list)
    #: None: not locked. A string: the lock's reason ("" when it gave none).
    locked: str | None = None
    nested: list[str] = field(default_factory=list)
    processes: list[str] = field(default_factory=list)
    #: The host gave no process table: "no live process" was not looked for, never found.
    processes_unknown: bool = False
    #: "held", "stranded" or "adopted" with its sentence, when the tree is someone's.
    protected: str = ""
    protected_why: str = ""
    standing: bool = False
    #: Why this is not a tree ddflow may remove at all ("" when it is): the primary checkout,
    #: or a directory git does not register that is outside ddflow's worktree root.
    not_ours: str = ""
    #: Porcelain status lines, for the digest only.
    status: list[str] = field(default_factory=list, repr=False)

    @property
    def holds_work(self) -> bool:
        """What git shows it holding beyond its base: unknown counts as work. Ignored files
        do not count: every tree holds some (a `.env`, a tool's state), and `--apply` has
        always removed a tree that holds nothing else."""
        return bool(not self.readable or self.uncommitted or self.untracked or self.unmerged != 0)

    @property
    def needs_force(self) -> bool:
        """`--apply` alone does not remove it: it holds work, or git refuses the plain removal."""
        return bool(self.holds_work or self.submodules or self.locked is not None)

    @property
    def needs_approval(self) -> bool:
        """OPERATOR Q71df8d9fc1: an agent forces by itself when the item is done or abandoned;
        every other tree (an open item's, or one no item claims) is the operator's to give up,
        WHATEVER a measurement shows in it: the rule must not rest on what git can see. So is
        a tree on a host that shows no process table: nobody could look for a process in it."""
        return not self.finished or self.processes_unknown

    @property
    def blockers(self) -> list[str]:
        """What no force and no approval overrides, as sentences."""
        out: list[str] = []
        if self.not_ours:
            out.append(self.not_ours)
        if self.protected:
            out.append(self.protected_why)
        if self.standing:
            out.append(f"you are standing in {self.path}: leave it first")
        if self.processes:
            out.append(
                f"a live process works in {self.path}: {', '.join(self.processes[:_SHOWN])}; "
                f"it ends first (ddflow never kills it)"
            )
        if self.nested:
            out.append(
                f"another worktree is nested inside it, and moving {self.path} would take "
                f"its files along: {', '.join(self.nested[:_SHOWN])}; remove the nested one first"
            )
        return out

    @property
    def verdict(self) -> str:
        if self.blockers:
            return REFUSED
        if not self.needs_force:
            return CLEAN
        return APPROVAL if self.needs_approval else FORCE

    def lines(self) -> list[str]:
        """What it holds that its base does not, one fact per line; [] when git shows nothing.
        A forced removal moves all of it, listed here or not, into the salvage folder."""
        out: list[str] = []
        if not self.readable:
            out.append(
                f"git cannot read it ({self.unreadable_why[:120]}): what it holds is unknown, "
                f"and the whole directory is moved as it is"
            )
        if self.unmerged > 0:
            out.append(
                f"{self.unmerged} unmerged commit(s) not on {self.base} (head {self.head[:12]})"
            )
        elif self.unmerged < 0 and self.readable:
            out.append(f"commits that could not be counted against {self.base}")
        for label, names in (
            ("uncommitted file(s)", self.uncommitted),
            ("untracked file(s)", self.untracked),
            ("ignored file(s) beyond caches", self.ignored),
        ):
            if names:
                out.append(f"{len(names)} {label}: {_some(names)}")
        if self.in_progress:
            out.append(f"an unfinished {self.in_progress}")
        if self.submodules:
            out.append(f"{len(self.submodules)} initialised submodule(s): {_some(self.submodules)}")
        if self.locked is not None:
            out.append(f"it is locked ({self.locked or 'no reason given'}): the lock goes with it")
        if self.detached and self.readable:
            out.append("HEAD is detached: no branch names its commits")
        if out and self.processes_unknown:
            out.append(
                "this host shows no process table: a process working in it could not be looked for"
            )
        return out

    def digest(self) -> str:
        """The tree as the operator was shown it: what an approval is of."""
        return content_digest(
            "\n".join(
                [
                    self.path,
                    self.head,
                    str(self.unmerged),
                    self.in_progress,
                    "readable" if self.readable else "unreadable",
                    "" if self.locked is None else f"locked:{self.locked}",
                    *sorted(self.status),
                ]
            )
        )

    def row(self) -> dict[str, Any]:
        """The wire form: the facts, the lines and the verdict."""
        return {
            "name": self.name,
            "path": self.path,
            "branch": self.branch,
            "item": self.item,
            "item_state": self.item_state,
            "readable": self.readable,
            "head": self.head,
            "uncommitted": list(self.uncommitted),
            "untracked": list(self.untracked),
            "ignored": list(self.ignored),
            "unmerged": self.unmerged,
            "in_progress": self.in_progress,
            "submodules": list(self.submodules),
            "locked": self.locked,
            "nested": list(self.nested),
            "processes": list(self.processes),
            "holds": self.lines(),
            "blockers": self.blockers,
            "verdict": self.verdict,
            "saved": "",
            "ref": "",
        }


def _some(names: list[str]) -> str:
    more = len(names) - _SHOWN
    return ", ".join(names[:_SHOWN]) + (f" and {more} more" if more > 0 else "")


def _inside(path: Path, where: str) -> bool:
    try:
        here = Path(where).resolve()
    except OSError:
        return False
    return here == path or path in here.parents


#: The index mode of a submodule's entry.
_GITLINK = "160000 "


class AdminUnknown(RuntimeError):
    """Whether git keeps a directory for the tree could not be established: never "none"."""


def registration(root: Path, tree: Path) -> str:
    """Git's admin directory for ``tree`` ("" when it keeps none): the entry whose `gitdir`
    names this tree's `.git`, read without asking the tree. Raises `AdminUnknown` when that
    cannot be told (git's directory not found, or an entry that cannot be read): the answer
    "none" is only given when every entry was read and none is this tree's."""
    common = W.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common.ok or not common.out.strip():
        raise AdminUnknown(
            f"git could not locate its directory: {(common.err or common.out).strip()}"
        )
    want = (tree / ".git").resolve()
    admin_root = Path(common.out.strip()) / "worktrees"
    try:
        admins = sorted(admin_root.iterdir()) if admin_root.is_dir() else []
    except OSError as exc:
        raise AdminUnknown(f"{admin_root} could not be listed: {exc}") from exc
    for admin in admins:
        try:
            recorded = (admin / "gitdir").read_text(encoding="utf-8").strip()
        except OSError as exc:
            # one unreadable entry may be this tree's: its index, lock and submodule
            # repositories must not be left behind on a guess
            raise AdminUnknown(f"git's entry {admin} could not be read: {exc}") from exc
        if (admin / recorded).resolve() == want:
            return str(admin)
    return ""


def live_processes(tree: Path, table: procscan.ProcTable | None = None) -> list[str]:
    """This user's processes whose working directory is the tree or inside it, as
    ``pid N (name)``. A host with no readable process table answers none: it cannot say."""
    table = procscan.DEFAULT if table is None else table
    return [
        f"pid {p.pid} ({p.comm})"
        for p in table.snapshot()
        if p.cwd and p.pid != proc.current_pid() and _inside(tree, p.cwd)
    ]


def _in_progress(tree: Path) -> str:
    for name, what in _IN_PROGRESS:
        at = W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)
        if at.ok and at.out.strip() and Path(at.out.strip()).exists():
            return what
    return ""


def _submodules(tree: Path) -> list[str]:
    """The submodules the tree's index names and its directory holds: git refuses the plain
    removal of a tree with one. For the report only; a forced removal lists nothing."""
    listed = W.git(tree, "ls-files", "--stage")
    out = []
    for line in listed.out.splitlines() if listed.ok else ():
        meta, _, path = line.partition("\t")  # "<mode> <sha> <stage>\t<path>"
        if meta.startswith(_GITLINK) and path and (tree / path / ".git").exists():
            out.append(path)
    return sorted(set(out))


def not_its_own(tree: Path) -> str:
    """Why git, asked in tree, would answer for ANOTHER checkout ("" when it would not): a
    tree whose `.git` link is gone sits inside the primary, so git walks up and reports the
    primary's state as this tree's. That is not a measurement of the tree."""
    top = W.git(tree, "rev-parse", "--show-toplevel")
    if not top.ok or not top.out.strip():
        return ""  # git cannot read it at all: the status call says why
    if Path(top.out.strip()).resolve() == Path(tree).resolve():
        return ""
    return f"its .git link is missing: git answers for {top.out.strip()} instead"


def _own(path: str, own: tuple[str, ...]) -> bool:
    """Is the ignored ``path`` ddflow's own in the tree: its `.ddflow/` folder, or a file it
    copied in from the primary (`[worktree].local_files`)? Neither is the tree's work."""
    name = path.rstrip("/")
    return name == ".ddflow" or name.startswith(".ddflow/") or name in own


def _measure(loss: Loss, tree: Path, own: tuple[str, ...] = ()) -> None:
    foreign = not_its_own(tree)
    work = W.tree_work(tree, loss.base) if not foreign else None
    if work is None or not work.readable:
        loss.readable, loss.unreadable_why = False, foreign or work.msg
        loss.unmerged = -1
        return
    loss.unmerged = work.ahead
    kept = [
        e for e in work.entries if not W.is_cache(e.path) and not (e.ignored and _own(e.path, own))
    ]
    loss.status = sorted(e.line() for e in kept)
    for e in kept:
        (loss.ignored if e.ignored else loss.untracked if e.untracked else loss.uncommitted).append(
            e.path
        )
    loss.head = W.git(tree, "rev-parse", "--verify", "HEAD").out.strip()
    loss.detached = not W.git(tree, "symbolic-ref", "-q", "HEAD").ok
    loss.in_progress = _in_progress(tree)
    loss.submodules = _submodules(tree)


def _place(loss: Loss, root: Path, here: Path, ours: Path | None) -> None:
    """Where the tree stands in git's own list: registered, locked, nested in, and whether it
    is a tree ddflow may remove at all."""
    entries = W.list_worktrees(root)
    mine = next((e for e in entries if _key(e.get("worktree", "")) == str(here)), None)
    loss.registered = mine is not None
    if mine is not None and "locked" in mine:
        reason = mine["locked"]
        loss.locked = "" if reason == "true" else reason
    loss.nested = sorted(
        e["worktree"]
        for e in entries
        if e.get("worktree") and here in Path(e["worktree"]).resolve().parents
    )
    if here == root.resolve():
        loss.not_ours = f"{loss.path} is the primary checkout, which ddflow never removes"
    elif mine is None and (ours is None or ours.resolve() not in here.parents):
        loss.not_ours = (
            f"{loss.path} is not a worktree git registers for this repository, and it is "
            f"outside ddflow's worktree root: ddflow removes only what it made"
        )


def assess(
    root: Path,
    tree: Path,
    *,
    base: str,
    branch: str = "",
    item: Any = None,
    guard: _Protected | None = None,
    callers: tuple[Path | None, ...] = (),
    table: procscan.ProcTable | None = None,
    ours: Path | None = None,
    own: tuple[str, ...] = (),
) -> Loss:
    """Measure ``tree``. Reads only: nothing is moved or removed here. ``ours`` is
    ddflow's worktree root (where an unregistered directory may still be ddflow's); ``own``
    the ignored files ddflow itself copied into the tree."""
    tree = Path(tree)
    here = tree.resolve()
    loss = Loss(name=tree.name, path=str(tree), branch=branch, base=base)
    if item is not None:
        # a removed item is out of the queue whatever state it was left in (B37d52cecc7)
        loss.item, loss.item_state = item.id, "removed" if item.removed else item.state
        loss.finished = bool(item.terminal or item.removed)
    _place(loss, root, here, ours)
    _measure(loss, tree, own)
    loss.processes = live_processes(here, table)
    loss.processes_unknown = not (procscan.DEFAULT if table is None else table).available()
    loss.standing = any(w is not None and _inside(here, str(w)) for w in callers)
    if guard is not None:
        loss.protected, loss.protected_why = guard.why(str(tree), branch)
    return loss
