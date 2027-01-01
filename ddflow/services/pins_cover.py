"""Which behavioural pin content on a branch nobody approved (Bb63b008bba).

A merge leaves pin files out of review staleness, so the approval behind `ddflow pins regenerate`
is the only check on them, and a test run with `DDFLOW_UPDATE_GOLDEN=1` or `--snapshot-update`
never asked for one. An approved (or a person's) re-recording leaves a `pins.regenerated` event
whose ``vouched`` field names each file's git blob before and after. Here every blob of a
behavioural pin on a branch is traced back to such a record or to the target:

* a commit the target holds, and a blob of the fork point, are the target's;
* a commit that did not touch the file is judged by its parent;
* a merge commit (a sync) must hold one parent's blob, or git's own clean merge of the two;
* any other commit must hold a vouched blob, or its parent's with a vouched change applied (what
  a rebase leaves).

Which pins are behavioural is the operator's configuration and the TARGET's recipes, joined with
the branch's, so a branch cannot reclassify its way past. Read-only except for the git objects
`git merge-tree` and `hash-object -w` write. A question git cannot answer is `CannotTell`, never
"approved". A
branch landed by hand is judged against what its base was before: the merge commit says so, else
the base's own reflog (what it held before it first held the branch's tip, whatever moved it).

The boundary: `ddflow merge` judges the branch before anything lands, and that is the control.
What reached the base by raw git is the base's own content from then on. The completion of an item
landed that way is a backstop that reads what git still remembers: it finds a plain hand landing,
not one after which the branch went on, moved back or was made again, nor a pin committed to the
base directly. Refusing raw landings on the base is the way to close that (B400d32c560)."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from ..adapters import fs, fsio
from ..adapters import git as G
from ..config import Config
from ..core.globs import under_any
from . import pins as PN
from . import pins_derived as PD

EVENT = "pins.regenerated"
#: The blob of a file that is not there.
ABSENT = ""
#: path -> the (before, after) blobs an approval or a person vouched for.
Vouched = dict[str, list[tuple[str, str]]]


class CannotTell(RuntimeError):
    """Git (or a recipes file) gave no answer: the caller must not read it as approved."""


@dataclass(frozen=True)
class Unapproved:
    path: str
    #: The recipe that re-records it on the branch; "" when the branch dropped the recipe.
    recipe: str
    commit: str


def vouched_of(events: Iterable) -> Vouched:
    """The blobs the log's `pins.regenerated` events vouch for."""
    out: Vouched = {}
    for ev in events:
        said = ev.data.get("vouched") if ev.kind == EVENT else None
        for path, pair in said.items() if isinstance(said, dict) else ():
            if isinstance(pair, list) and [type(b) for b in pair] == [str, str]:
                out.setdefault(path, []).append((pair[0], pair[1]))
    return out


def _git(repo: Path, *args: str, **kw) -> G.GitResult:
    r = G.run(repo, *args, **kw)
    if not r.ok:
        raise CannotTell(f"git {args[0]} failed: {r.err or r.out or f'exit {r.code}'}")
    return r


def named(path: str) -> str:
    """``path`` as the event log and a message can hold it, one name per file: its own, or for one
    that is not UTF-8 ``/raw/`` (no path in a repository starts with ``/``) and its bytes escaped."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raw = _raw(path).replace(b"\\", b"\\\\")
        return "/raw/" + raw.decode("utf-8", "backslashreplace")
    return path


def _raw(text: str) -> bytes:
    """``text`` holding file names, as the bytes git gave them (a name need not be UTF-8)."""
    return text.encode("utf-8", "surrogateescape")


def _commit(repo: Path, rev: str) -> str:
    sha = G.commit_of(repo, rev)
    if not sha:
        raise CannotTell(f"{rev!r} names no commit")
    return sha


def _is_ancestor(repo: Path, a: str, b: str) -> bool:
    got = G.is_ancestor(repo, a, b)
    if got is None:
        raise CannotTell(f"git could not relate {a[:12]} and {b[:12]}")
    return got


def _descendants(repo: Path, commit: str, target: str) -> set[str]:
    """``commit`` and every commit up to ``target`` that holds it."""
    span = f"{commit}..{target}"
    return {commit, *_git(repo, "rev-list", "--ancestry-path", span).out.split()}


@dataclass(frozen=True)
class _Move:
    """One reflog entry: what the ref became, when, and the words of what moved it."""

    sha: str
    at: int
    what: str


def _moves(repo: Path, ref: str) -> list[_Move]:
    """The reflog of the branch ``ref``, newest first; [] when it is no branch or has none."""
    name = G.run(repo, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", ref)
    if not name.out.startswith("refs/"):
        return []
    fmt = ("--date=unix", "--format=%H %gd %gs")
    lines = _git(repo, "reflog", "show", *fmt, ref, "--").out.splitlines()
    out = []
    for ln in lines:
        sha, _, rest = ln.partition(" ")
        when, _, what = rest.partition("@{")[2].partition("}")  # no ref name holds "@{"
        out.append(_Move(sha, int(when or 0), what.strip()))
    return out


def _taken_from(base: list[_Move], tip: str, branch: list[_Move], target: str) -> bool:
    """Did the branch get ``tip`` from its base (it was created there, or brought up to it) and
    not the other way round? The one that held the commit first had it; within the same second
    the words decide."""
    theirs = [m.at for m in base if m.sha == tip]
    mine = [m for m in branch if m.sha == tip]
    if not theirs or not mine:
        return False
    first = mine[-1]
    if min(theirs) != first.at:
        return min(theirs) < first.at
    created = first.what.startswith("branch: Created")
    return created or first.what == f"merge {target}: Fast-forward"


def _before_it(repo: Path, target: str, now: str, tip: str, branch: str) -> str:
    """What the base was before it first held ``tip``, by its own reflog; "" when the branch took
    the commit from the base. No reflog that goes back so far is `CannotTell`."""
    base, mine = _moves(repo, target), _moves(repo, branch)
    if not mine:
        raise CannotTell(f"{branch} has no reflog to say which commits it made")
    if _taken_from(base, tip, mine, target):
        return ""
    held = _descendants(repo, tip, now)
    own = {m.sha for m in mine if not _taken_from(base, m.sha, mine, target)}
    first = max((i for i, m in enumerate(base) if m.sha in held), default=-1)  # newest first
    past = next((m.sha for m in base[first + 1 :] if m.sha not in own), "")
    if not past:
        raise CannotTell(f"no reflog says what {target} was before it held {branch}'s commits")
    return past


def merged_with(repo: Path, target: str, commit: str) -> tuple[str, str]:
    """``(before, the merge commit)`` of the merge that brought ``commit`` into ``target``;
    ("", "") when none did: it is not there, or on the target's own line."""
    commit, now = _commit(repo, commit), _commit(repo, target)
    if not _is_ancestor(repo, commit, now):
        return "", ""
    held = _descendants(repo, commit, now)
    chain = _git(repo, "rev-list", "--first-parent", f"{commit}..{now}").out.split()
    brought = next((c for c in reversed(chain) if c in held), "")
    before = G.commit_of(repo, f"{brought}^1") if brought else ""
    return (before, brought) if before and before not in held else ("", "")


def landing(repo: Path, target: str, tip: str, branch: str) -> tuple[str, str]:
    """What ``tip`` is judged against, and the commit to judge. A ``branch`` the target already
    holds was landed by hand: it is judged against what the target was before, not against
    itself; when a merge commit brought it, up to that commit (it may have written a file).
    ``branch`` "" (a detached HEAD) is nobody's landing."""
    tip, now = _commit(repo, tip), _commit(repo, target)
    if branch in ("", target) or not _is_ancestor(repo, tip, now):
        return now, tip
    before, brought = merged_with(repo, target, tip)
    if brought:
        return before, brought
    return _before_it(repo, target, now, tip, branch) or now, tip


def recipes_at(repo: Path, cfg: Config, rev: str) -> list[PN.Recipe]:
    """The recipes ``rev`` commits; [] when it has no recipes file."""
    name = cfg.pins.recipes_file
    if not _git(repo, "ls-tree", rev, "--", name).out:
        return []
    raw = _git(repo, "cat-file", "blob", f"{rev}:{name}", binary=True).out_bytes or b""
    with fsio.scratch_dir("ddflow-pins-") as d:
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(raw)
        try:
            return PN.load_recipes(d, cfg)
        except ValueError as exc:
            raise CannotTell(f"the recipes at {rev[:12]}: {exc}") from exc


def behavioural(cfg: Config, recipes: Iterable[PN.Recipe]) -> list[PN.Recipe]:
    """The recipes that are not derived: one in neither list counts as behavioural."""
    return [r for r in recipes if not PD.is_derived(r.name, cfg.pins.derived, cfg.pins.behavioural)]


def _owner(path: str, recipes: Iterable[PN.Recipe]) -> str:
    return next((r.name for r in recipes if under_any(path, r.files)), "")


class _History:
    """The blobs of the commits a branch has and its target lacks, and who vouches for them."""

    def __init__(self, repo: Path, target: str, tip: str, vouched: Vouched) -> None:
        self.repo, self.target, self.tip = repo, target, tip
        self.fork = _git(repo, "merge-base", target, tip).out.split()[0]
        self.vouched = vouched
        lines = _git(repo, "rev-list", "--parents", tip, f"^{target}").out.splitlines()
        self.parents = {c: ps for c, *ps in (ln.split() for ln in lines)}
        self._blobs: dict[str, dict[str, str]] = {}
        self._seen: dict[tuple[str, str], str] = {}

    def blob(self, commit: str, path: str) -> str:
        if path not in self._blobs:
            self._blobs[path] = self._read_blobs(path)
        return self._blobs[path][commit]

    def _read_blobs(self, path: str) -> dict[str, str]:
        if "\n" in path:
            raise CannotTell(f"a pin file name holds a newline: {path!r}")
        wanted = {self.fork, self.tip, *self.parents}
        commits = sorted(wanted.union(*self.parents.values()))
        feed = "".join(f"{c}:{path}\n" for c in commits)
        said = _git(self.repo, "cat-file", "--batch-check", input=_raw(feed)).out.split("\n")
        if len(said) != len(commits):
            raise CannotTell(f"git cat-file answered {len(said)} of {len(commits)} lookups")
        return {
            c: ABSENT if ln.endswith(" missing") else ln.split()[0]
            for c, ln in zip(commits, said, strict=True)
        }

    def settled(self, path: str, blob: str) -> bool:
        """Is ``blob`` what the branch took from the target, or vouched for? Not what the target
        holds NOW: that may be this very change, squashed onto it by hand."""
        return blob == self.blob(self.fork, path) or any(
            blob == after for _b, after in self.vouched.get(named(path), ())
        )

    def unapproved_at(self, commit: str, path: str) -> str:
        """The commit that gave ``path`` content nobody vouched for, "" when there is none."""
        walked = []
        while (commit, path) not in self._seen:
            try:
                step = self._step(commit, path)
            except RecursionError:  # side branches merged into side branches, too deep to follow
                raise CannotTell(f"merges nested too deep around {commit[:12]}") from None
            if step in ("", commit):
                self._seen[commit, path] = step
            else:
                walked.append(commit)
                commit = step
        verdict = self._seen[commit, path]
        self._seen.update({(c, path): verdict for c in walked})
        return verdict

    def _step(self, commit: str, path: str) -> str:
        """ "" = vouched for here, ``commit`` = this commit is the culprit, else the parent whose
        verdict is this commit's."""
        if commit not in self.parents:
            return ""
        blob = self.blob(commit, path)
        parents = self.parents[commit]
        if self.settled(path, blob):
            return ""
        if not parents:
            return commit
        same = [p for p in parents if self.blob(p, path) == blob]
        if same:
            # the side that is vouched for, whichever parent it is
            return next((p for p in same[:-1] if not self.unapproved_at(p, path)), same[-1])
        if len(parents) == 1:
            return parents[0] if self._replayed(parents[0], path, blob) else commit
        if len(parents) > 2 or not self._merged(parents, path, blob):  # noqa: PLR2004 -- two sides
            return commit
        return parents[0] if not self.unapproved_at(parents[1], path) else commit

    def _replayed(self, parent: str, path: str, blob: str) -> bool:
        """Is ``blob`` the parent's content with one vouched change applied (a rebase)?"""
        mine = self.blob(parent, path)
        return any(
            self._merge_file(mine, before, after, blob)
            for before, after in self.vouched.get(named(path), ())
        )

    def _merged(self, parents: list[str], path: str, blob: str) -> bool:
        """Is ``blob`` what git makes of the two parents by itself?"""
        a, b = parents
        opts = ("--write-tree", "--no-messages", "--name-only")
        tree = G.run(self.repo, "merge-tree", *opts, "-z", a, b, binary=True)
        said = [str(x, "utf-8", "surrogateescape") for x in (tree.out_bytes or b"").split(b"\0")]
        made, conflicted = said[0].strip(), said[1:]
        # exit 1 is a conflict somewhere: the tree is still named, then the files in conflict
        if made and tree.code in (0, 1) and path not in conflicted:
            got = G.run(self.repo, "rev-parse", "--verify", f"{made}:{path}")
            if got.ok and got.out == blob:
                return True
        # a clone with other merge drivers installed than the one that made the merge
        base = G.run(self.repo, "merge-base", a, b)
        return base.ok and self._merge_file(
            self.blob(a, path), self._blob_at(base.out.split()[0], path), self.blob(b, path), blob
        )

    def _blob_at(self, commit: str, path: str) -> str:
        r = G.run(self.repo, "rev-parse", "--verify", f"{commit}:{path}")
        return r.out if r.ok else ABSENT

    def _merge_file(self, ours: str, base: str, theirs: str, want: str) -> bool:
        return merges_to(self.repo, ours, base, theirs, want)


def merges_to(repo: Path, ours: str, base: str, theirs: str, want: str) -> bool:
    """Does a clean three-way merge of the blobs give exactly ``want``: is it the change from
    ``base`` to ``theirs``, made on ``ours``?"""
    if ABSENT in (ours, base, theirs, want):
        return False
    got = [G.run(repo, "cat-file", "blob", b, binary=True) for b in (ours, base, theirs, want)]
    if not all(r.ok for r in got):
        return False  # a blob git no longer has vouches for nothing
    with fsio.scratch_dir("ddflow-pins-") as d:
        for name, r in zip(("ours", "base", "theirs"), got, strict=False):
            (d / name).write_bytes(r.out_bytes or b"")
        made = G.run(d, "merge-file", "-p", "ours", "base", "theirs", binary=True)
    return made.ok and made.out_bytes == got[3].out_bytes


def unapproved(
    repo: Path,
    cfg: Config,
    target: str,
    tip: str,
    events: Callable[[], Iterable],
    *,
    branch: str = "",
) -> list[Unapproved]:
    """The behavioural pin files whose content at ``tip`` differs from what it forked from
    ``target`` with and that nobody vouched for. ``events`` is read only when a pin changed.
    A file deleted together with its recipe is left to review: the recipes file is read there."""
    target, tip = landing(repo, target, tip, branch or tip)
    span = (_git(repo, "merge-base", target, tip).out.split()[0], tip)
    raw = _git(repo, "diff", "--name-only", "--no-renames", *span, z=True).paths() or []
    if not raw:
        return []
    mine = behavioural(cfg, recipes_at(repo, cfg, tip))
    guarded = [*mine, *behavioural(cfg, recipes_at(repo, cfg, target))]
    changed = [p for p in raw if _owner(p, guarded)]
    if not changed:
        return []
    story = _History(repo, target, tip, vouched_of(events()))
    forked = behavioural(cfg, recipes_at(repo, cfg, story.fork))
    out = []
    for path in changed:
        recipe = _owner(path, mine)
        if not recipe and story.blob(tip, path) == ABSENT and _owner(path, forked):
            continue  # the branch dropped the recipe with its file
        if commit := story.unapproved_at(tip, path):
            out.append(Unapproved(path, recipe, commit))
    return out


def _plain(files: Iterable[str]) -> list[str]:
    """`ls-tree` takes paths, not pathspecs."""
    return [f.rstrip("/") for f in files]


@dataclass(frozen=True)
class Owed:
    """A pin file of the working tree whose content nobody vouched for."""

    path: str
    #: Its blob at the fork point (what the person is shown the change from).
    base: str
    #: Its blob at HEAD, and as it stands now.
    head: str
    now: str


def _blobs_in(tree: Path, files: tuple[str, ...]) -> dict[str, str]:
    """{path: blob} of the files under ``files`` as they stand in ``tree``, written to the object
    store with the filters a commit would apply."""
    listed = _git(
        tree,
        "ls-files",
        "--cached",
        "--others",
        "--exclude-standard",
        "--",
        *_literal(files),
        z=True,
    )
    there = sorted(
        {p for p in listed.paths() or [] if (tree / p).is_symlink() or (tree / p).is_file()}
    )
    if any("\n" in p for p in there):
        raise CannotTell("a pin file name holds a newline")
    links = [p for p in there if (tree / p).is_symlink()]  # git stores where a link points
    out = {
        p: _git(tree, "hash-object", "-w", "--stdin", input=fs.read_link_bytes(tree / p)).out
        for p in links
    }
    if found := [p for p in there if p not in out]:
        feed = "".join(f"{p}\n" for p in found)
        got = _git(tree, "hash-object", "-w", "--stdin-paths", input=_raw(feed)).out.split()
        out.update(zip(found, got, strict=True))
    return out


def _literal(files: Iterable[str]) -> list[str]:
    return [f":(literal){f.rstrip('/')}" for f in files]


def owed_in_tree(
    tree: Path, cfg: Config, target: str, recipes: Iterable[PN.Recipe], events: Iterable
) -> list[Owed]:
    """The files of the behavioural ``recipes`` in the working ``tree`` whose content, committed
    or not, nobody vouched for."""
    files = tuple(f for r in behavioural(cfg, recipes) for f in r.files)
    if not files:
        return []
    top = Path(_git(tree, "rev-parse", "--show-toplevel").out)
    tip = _commit(top, "HEAD")
    on = G.run(top, "symbolic-ref", "--quiet", "--short", "HEAD")
    base, _head = landing(top, target, tip, on.out if on.ok else "")
    story = _History(top, base, tip, vouched_of(events))
    now = _blobs_in(top, files)
    held: set[str] = set()  # at HEAD, and where the branch forked: a file it deleted is owed too
    for rev in (tip, story.fork):
        there = _git(top, "ls-tree", "-r", "--name-only", rev, "--", *_plain(files), z=True)
        held |= set(there.paths() or [])
    out = []
    for path in sorted({*now, *held}):
        head, here = story.blob(tip, path), now.get(path, ABSENT)
        fine = not story.unapproved_at(tip, path) if here == head else story.settled(path, here)
        if not fine:
            out.append(Owed(path, story.blob(story.fork, path), head, here))
    return out
