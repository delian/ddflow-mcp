"""What removing one worktree would lose, measured and changed by nothing (CLN-force-any-worktree).

`assess` is the first half of `cleanup --force`: every fact a forced removal has to answer
for, read from git, the leases and the process table. `Loss.lines` is what the first call
prints; `Loss.blockers` what no force overrides (a live lease, a live process, a worktree
nested inside); `Loss.verdict` who may force. It imports nothing from the rest of the package
but `model`, so `salvage` and `force` build on it without a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import proc, procscan
from ...core.digest import content_digest
from ...infra import fsio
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
    #: The registration whose link a broken `.git` file can be pointed back at ("" = none).
    repair: str = ""
    #: Files beyond caches in a tree git cannot read (everything is copied, nothing is diffed).
    files: int = 0
    head: str = ""
    detached: bool = False
    uncommitted: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    #: Commits not on the base; -1 when git could not count them (never read as zero).
    unmerged: int = 0
    in_progress: str = ""
    submodules: list[str] = field(default_factory=list)
    #: Per submodule holding commits no remote of it has (on any branch, tag or its stash),
    #: one sentence. Such commits are work although the tree's own status shows none.
    submodule_work: list[str] = field(default_factory=list)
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
    #: Size and change time of every file a removal would lose, and each submodule's head and
    #: status, for the digest only: an edit that leaves the status lines alone still moves it.
    content: list[str] = field(default_factory=list, repr=False)

    @property
    def holds_work(self) -> bool:
        """Anything that exists nowhere else: unknown counts as work. Ignored files are saved
        with the rest but do not count: every tree holds some (a `.env`, a tool's state), and
        `--apply` has always removed a tree that holds nothing else."""
        return bool(
            not self.readable
            or self.uncommitted
            or self.untracked
            or self.unmerged != 0
            or self.submodule_work
        )

    @property
    def needs_force(self) -> bool:
        """`--apply` alone cannot remove it: it holds work, or git refuses the plain removal."""
        return bool(self.holds_work or self.submodules or self.locked is not None)

    @property
    def needs_approval(self) -> bool:
        """OPERATOR Q71df8d9fc1: an agent forces by itself when the item is done or abandoned;
        a tree of an open item (or of no item) that holds work, or that someone locked, is the
        operator's to give up."""
        if self.processes_unknown and self.needs_force:
            return True  # nobody could look for a process working in it: never on a rule
        return not self.finished and (self.holds_work or self.locked is not None)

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
                f"another worktree is nested inside it, and removing {self.path} would delete "
                f"its files: {', '.join(self.nested[:_SHOWN])}; remove the nested one first"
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
        """What would be lost, one fact per line; [] when nothing would."""
        out: list[str] = []
        if not self.readable:
            how = (
                "its link to the repository is broken and is repaired first, then it is "
                "measured and saved like any other tree"
                if self.repair
                else "every file beyond caches is copied as it is"
            )
            out.append(
                f"git cannot read it ({self.unreadable_why[:120]}): {self.files} file(s); {how}"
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
        out.extend(self.submodule_work)
        if self.locked is not None:
            out.append(f"it is locked ({self.locked or 'no reason given'}): the lock is taken off")
        if self.detached and self.readable:
            out.append("HEAD is detached: no branch names its commits")
        if out and self.processes_unknown:
            out.append(
                "this host shows no process table: a process working in it could not be looked for"
            )
        return out

    def digest(self) -> str:
        """The tree as it was measured: what an approval is of, and what must not have moved
        between the save and the removal."""
        return content_digest(
            "\n".join(
                [
                    self.path,
                    self.head,
                    str(self.unmerged),
                    self.in_progress,
                    "readable" if self.readable else f"unreadable:{self.files}",
                    "" if self.locked is None else f"locked:{self.locked}",
                    *sorted(self.status),
                    *self.content,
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
            "files": self.files,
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
            "lost": self.lines(),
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
#: The commits a repository holds that none of its remotes has, as `git rev-list` arguments.
LOCAL_ONLY = ("HEAD", "--all", "--not", "--remotes")


def _raise(exc: OSError) -> None:
    raise exc


def _listed(tree: Path, *, whole: bool = False) -> list[Path]:
    """`work_files` for a measurement: a directory that cannot be listed is named as itself,
    so the count and the digest still stand; the save that follows raises on it."""
    try:
        return work_files(tree, whole=whole)
    except OSError:
        return [tree]


def work_files(tree: Path, *, whole: bool = False) -> list[Path]:
    """Every file of ``tree`` beyond caches and git's own link, for a tree git cannot read.
    A repository of its own below the tree is content: its `.git` directory comes too, since
    its commits live nowhere else. ``whole``: ``tree`` is such content itself, so its own
    `.git` is kept as well. A link to a directory is a file here (never followed), and a
    directory that cannot be listed raises its OSError: nothing is left out in silence."""
    out: list[Path] = []
    for folder, dirs, names in fsio.walk(tree, onerror=_raise):
        here = Path(folder)
        top = not whole and here == tree
        dirs[:] = sorted(d for d in dirs if not (top and d == ".git") and d not in W.CACHES)
        out.extend(here / d for d in dirs if (here / d).is_symlink())
        out.extend(here / n for n in sorted(names) if not (top and n == ".git"))
    return out


def fingerprint(tree: Path, names: list[str] | None = None) -> list[str]:
    """``path size change-time`` of each file under ``names`` (None: every work file of
    ``tree``), a directory read through. A file that cannot be read says so, never nothing."""
    files: list[Path] = []
    for name in sorted(names) if names is not None else ():
        at = tree / name.rstrip("/")
        files.extend(_listed(at, whole=True) if at.is_dir() and not at.is_symlink() else [at])
    if names is None:
        files = _listed(tree)
    out = []
    for f in files:
        try:
            st = f.lstat()
            out.append(f"{f.relative_to(tree).as_posix()} {st.st_size} {st.st_mtime_ns}")
        except OSError as exc:
            out.append(f"{f.relative_to(tree).as_posix()} ?{type(exc).__name__}")
    return out


def _submodule_commits(tree: Path, sub: str) -> str:
    """The sentence for commits only this copy of the submodule holds ("" when none). A count
    git could not give is work that could not be ruled out, never zero."""
    n = W.git(tree / sub, "rev-list", "--count", *LOCAL_ONLY)
    count = n.out.strip()
    if not n.ok or not count.isdigit():
        return f"submodule {sub}: commits that could not be counted"
    return f"submodule {sub}: {count} commit(s) no remote of it has" if int(count) else ""


def _submodule_state(tree: Path, sub: str) -> list[str]:
    """One submodule as the digest sees it: its head, every ref, its status lines and its
    files."""
    at = tree / sub
    refs = W.git(at, "for-each-ref", "--format=%(refname) %(objectname)").out.splitlines()
    return [*_submodule_work_state(at, sub), *(f"{sub} ref {r}" for r in sorted(refs))]


def _submodule_work_state(at: Path, sub: str) -> list[str]:
    work = W.tree_work(at)
    head = W.git(at, "rev-parse", "--verify", "HEAD").out.strip()
    if not work.readable:
        return [f"submodule {sub} {head} unreadable", *fingerprint(at)]
    entries = [e for e in work.entries if not W.is_cache(e.path)]
    return [
        f"submodule {sub} {head}",
        *sorted(e.line() for e in entries),
        *(f"{sub}/{line}" for line in fingerprint(at, [e.path for e in entries])),
    ]


def registration(root: Path, tree: Path) -> str:
    """Git's admin directory for ``tree`` ("" when it keeps none): the entry whose `gitdir`
    names this tree's `.git`, read without asking the tree."""
    common = W.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common.ok:
        return ""
    want = (tree / ".git").resolve()
    admin_root = Path(common.out.strip()) / "worktrees"
    for admin in sorted(admin_root.glob("*")) if admin_root.is_dir() else ():
        try:
            recorded = (admin / "gitdir").read_text(encoding="utf-8").strip()
        except OSError:
            continue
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


def _repositories_inside(tree: Path) -> list[str]:
    """Every directory below ``tree`` that holds a repository of its own, read from the files
    alone: what is left to ask when git cannot list the submodules."""
    out = []
    for folder, dirs, names in fsio.walk(tree):
        here = Path(folder)
        if here != tree and (".git" in dirs or ".git" in names):
            out.append(here.relative_to(tree).as_posix())
            dirs[:] = []  # its inside is its own to measure
            continue
        dirs[:] = sorted(d for d in dirs if d != ".git" and d not in W.CACHES)
    return sorted(out)


def _submodules(tree: Path) -> list[str]:
    """The initialised submodules: the ones whose own repository a removal deletes. They are
    read from the index (a gitlink whose directory holds a repository), never from
    `.gitmodules`, which an uncommitted edit can remove. A git that cannot list them never
    means there are none: the directories answer instead."""
    listed = W.git(tree, "ls-files", "--stage")
    if not listed.ok:
        return _repositories_inside(tree)
    out = []
    for line in listed.out.splitlines():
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


def _unlisted(tree: Path) -> str:
    """git's own warning that it could not open a directory of ``tree`` ("" when it could)."""
    err = W.git(tree, "status", "--porcelain", "--ignored").err
    return next((ln.strip() for ln in err.splitlines() if "could not open directory" in ln), "")


def _measure(loss: Loss, tree: Path, own: tuple[str, ...] = ()) -> None:
    foreign = not_its_own(tree)
    work = W.tree_work(tree, loss.base) if not foreign else None
    if work is None or not work.readable:
        loss.readable, loss.unreadable_why = False, foreign or work.msg
        loss.unmerged = -1
        loss.files = len(_listed(tree))
        loss.content = fingerprint(tree)
        return
    closed = _unlisted(tree)
    if closed:  # git lists nothing below a directory it cannot open: its status is not whole
        loss.readable, loss.unreadable_why = False, closed
        loss.unmerged = work.ahead
        loss.files = len(_listed(tree))
        loss.content = fingerprint(tree)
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
    inside = set(loss.submodules)
    loss.content = fingerprint(tree, [e.path for e in kept if e.path.rstrip("/") not in inside])
    for sub in loss.submodules:
        loss.content += _submodule_state(tree, sub)
        held = _submodule_commits(tree, sub)
        if held:
            loss.submodule_work.append(held)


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
    """Measure ``tree``. Reads only: nothing is repaired, saved or removed here. ``ours`` is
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
    if not loss.readable:
        loss.repair = registration(root, tree)
    loss.processes = live_processes(here, table)
    loss.processes_unknown = not (procscan.DEFAULT if table is None else table).available()
    loss.standing = any(w is not None and _inside(here, str(w)) for w in callers)
    if guard is not None:
        loss.protected, loss.protected_why = guard.why(str(tree), branch)
    return loss
