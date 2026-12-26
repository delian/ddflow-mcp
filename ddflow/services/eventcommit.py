"""Commit the event log: ddflow's own shards, nothing else (Bcd3512c891).

The log is the source of truth and is committed, but committing it was left to each
agent, and every claim writes a shard of its own in the primary checkout while the work
is committed in a worktree. Nothing committed those shards, so a clone or a pull got an
incomplete history. `commit_at` is called at the merge, complete, release and stop doors
(`[log].commit_events_at`).

It commits ONLY `.ddflow/events/*.jsonl`, with a pathspec so anything else staged in the
primary stays staged and untouched. The log holds no code, so its commit skips the
repository's hooks (they only delay it and let another lane's commit race in), and never
fails the operation that called it: a refusal is returned as text for the caller to
report.
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
from pathlib import Path

from ..adapters import git as G
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..core.secret_shapes import line_hit
from ..infra import worktree as W
from ..infra.fsio import LockTimeout, file_lock

EVENTS = ".ddflow/events"
#: Out-of-line gate evidence (B-gap-log-scale): committed with the shards that name it.
BLOBS = ".ddflow/blobs"


def uncommitted_shards(repo: Path) -> list[str] | None:
    """Event shards with changes git has not committed (new or appended); None when git
    could not tell, which is not the same as "all committed".

    `-z`, so a path git would C-quote (a space, a non-ASCII byte) is read as it is."""
    entries = G.status(repo, EVENTS, untracked="all")
    if entries is None:
        return None
    return sorted(e.path for e in entries if e.path.endswith(".jsonl"))


def shard_owner(rel: str) -> str:
    """The agent a shard belongs to: its file stem, ``<agent>-<cloneid>`` (one writer per
    shard, `infra.log._tier`). Naming a dirty shard by this is its owner, for `doctor`
    and the operator digest (DX-agent-end-commit)."""
    return Path(rel).stem


def uncommitted_shards_named(repo: Path) -> list[dict[str, object]] | None:
    """The event shards git has not committed, each named by OWNER (`shard_owner`) and AGE
    (whole seconds since the file last changed): what `doctor` and the operator digest
    print, so a finished or parked agent's left-over shard is traced to who left it and
    how long ago. None when git could not tell, which is not "none"."""
    listed = uncommitted_shards(repo)
    if listed is None:
        return None
    now = CLOCK.wall()
    out: list[dict[str, object]] = []
    for rel in listed:
        try:
            age = now - (Path(repo) / rel).stat().st_mtime
        except OSError:
            age = None  # the shard is gone or unreadable: its age is not known, not "just now"
        out.append(
            {
                "shard": rel,
                "owner": shard_owner(rel),
                "age_s": None if age is None else max(0, int(age)),
            }
        )
    return out


def dirty_other(repo: Path) -> list[str] | None:
    """Working-tree paths git reports changed that are NOT the event shards or their blobs
    (those the doors commit): a finished agent's config edits and other files, which no
    door takes. None when git could not tell, which is not "clean"."""
    entries = G.status(repo, ".", untracked="all")
    if entries is None:
        return None
    return sorted(
        e.path
        for e in entries
        if not e.path.startswith(EVENTS + "/") and not e.path.startswith(BLOBS + "/")
    )


#: How many dirty files the end-of-run note names before "...".
_OTHER_NAMED = 3


def dirty_files_note(repo: Path) -> str:
    """The end-of-run note a finished agent sees when the primary working tree still holds
    files no door commits (its config edits, whatever agent left them): names each file and
    the exact command to commit it, or "" when there are none. A git refusal is a note, never
    "".

    It WARNS, it never commits: who left a shared primary file dirty is not known here (a
    `.ddflow/config.toml` edit has no owner), so the note names the working tree's dirt and
    the command to commit IT, scoped to exactly those paths -- never `git add -A`, which
    would also stage a path outside the list (another agent's shard, a tag not shown)."""
    listed = dirty_other(repo)
    if listed is None:
        return "could not tell whether the working tree holds uncommitted files: git status failed"
    if not listed:
        return ""
    named = ", ".join(listed[:_OTHER_NAMED]) + (", ..." if len(listed) > _OTHER_NAMED else "")
    # `:(literal)` before each path stops git's pathspec magic, so a file named with a glob
    # char (`.ddflow/events*`) is not expanded to match another path (a shard) the note lists.
    add = " ".join(shlex.quote(f":(literal){p}") for p in listed)
    return (
        f"working tree holds {len(listed)} uncommitted file(s) the event-log commit does not "
        f"take ({named}); commit them with `git add -- {add} && git commit -m 'WIP' -- {add}`"
    )


def split_loose_blobs(repo: Path) -> tuple[list[str], list[str]] | None:
    """None when git could not list the blobs or a shard could not be read (not "none loose");
    else (named, orphans): the blob files git has not committed (they are only ever created,
    never changed), split by whether an event shard names them. One no shard names is nobody's
    and no door commits it. The shards are read only when there is a loose blob to place.

    An unscoped door commits every whole shard and every named blob together. A door scoped with
    ``commit_shards(only=...)`` takes only blobs named by the shards it takes and commits them
    separately, before the shard commit, so reverting one lane's shard removes no evidence. A
    later shard may name the same content-addressed blob without taking ownership of it."""
    entries = G.status(repo, BLOBS, untracked="all")
    if entries is None:
        return None
    loose = sorted(e.path for e in entries if e.path.endswith(".json"))
    if not loose:
        return [], []
    named = named_blobs(repo)
    if named is None:
        return None
    return (
        [rel for rel in loose if Path(rel).stem in named],
        [rel for rel in loose if Path(rel).stem not in named],
    )


def uncommitted_blobs(repo: Path) -> list[str]:
    """The loose blobs an event shard names: the ones that belong in a commit."""
    return (split_loose_blobs(repo) or ([], []))[0]


#: How a shard line names a blob: the stub's (and the repro link's) `sha256:<hex>`.
_NAMED = re.compile(rb"sha256:([0-9a-f]{64})")


#: How many orphan blobs a commit note names before it says "...".
_NAMED_ORPHANS = 3


def named_blobs(repo: Path) -> set[str] | None:
    """The hex digests that any event shard in ``repo`` names: the blobs that belong to a log.
    None when a shard could not be read: then what is named is not known, which is not "nothing"."""
    found: set[str] = set()
    for shard in sorted((Path(repo) / EVENTS).glob("*.jsonl")):
        try:
            found.update(m.decode() for m in _NAMED.findall(shard.read_bytes()))
        except OSError:
            return None
    return found


def orphan_blobs(repo: Path) -> list[str]:
    """Blob files, committed or not, that no event shard names (B-uncommitted-blobs-owner-unknown):
    whoever wrote one never logged the event that points at it, so it is nobody's, and nothing
    commits it."""
    root = Path(repo)
    files = sorted((root / BLOBS).glob("*/*.json")) if (root / BLOBS).is_dir() else []
    if not files:
        return []
    named = named_blobs(root)
    if named is None:  # a shard could not be read: say nothing rather than call blobs nobody's
        return []
    return [str(f.relative_to(root)) for f in files if f.stem not in named]


def _busy(repo: Path) -> str:
    """Why the primary must not be committed to right now, or ""."""
    gd = W.git(repo, "rev-parse", "--absolute-git-dir")
    if not gd.ok:
        return "not a git repository"
    git_dir = Path(gd.out.strip())
    if (git_dir / "index.lock").exists():
        return "another git command holds the index"
    return _unfinished(git_dir)


def _unfinished(git_dir: Path) -> str:
    """The merge, rebase or pick that is open in the checkout, or ""."""
    for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply"):
        if (git_dir / marker).exists():
            return f"a {marker.lower().replace('_head', '')} is in progress"
    return ""


def _off_default(repo: Path) -> str:
    """Why the event log must not be committed right now because it would land off the
    default branch, or "".

    A door (a release, above all) that runs while the primary checkout sits on an item
    branch would commit the events THERE and strand them off the default branch, where a
    clone or a pull reads the shared log (Baa48528523). The commit is left for the next
    door that runs on the default branch instead, so the release event itself is recorded
    on the default branch and nothing is stranded."""
    head = W.git(repo, "symbolic-ref", "--quiet", "HEAD")
    if not head.ok:
        return "HEAD is detached, not on a branch"
    branch = head.out.strip()
    dflt = W.default_branch(repo)
    if branch != f"refs/heads/{dflt}":
        return f"HEAD is on {branch!r}, not the default branch {dflt!r}"
    return ""


def whole(repo: Path, rel: str) -> bool:
    """True when every line of the shard parses as JSON: a shard another live process is
    in the middle of appending to ends in half a line, and committing that publishes a
    line nobody can read. Such a shard waits for the next door."""
    try:
        with open(Path(repo) / rel, encoding="utf-8") as f:
            return all(not ln.strip() or isinstance(json.loads(ln), dict) for ln in f)
    except (OSError, ValueError):
        return False


def commit_shards(
    repo: Path,
    reason: str,
    template: str = "events: {reason}",
    *,
    hold=None,
    wait_s: float = 20.0,
    only: frozenset[str] | None = None,
) -> tuple[str, str]:
    """(commit sha, note): the sha when shards were committed; the note says why not, or which
    shards were left out as half-written, or that HEAD moved ("" when there was nothing to say).

    ``hold`` is a context manager factory (the log's `transaction`). Under it the shards are
    read ONCE, each checked to hold whole lines, and nothing else is done (`_read_plan`).
    Then, outside it, a private index is built on
    HEAD as it is at that moment with exactly those bytes, and committed WITHOUT the project's
    hooks: the event log holds no code, so a pre-commit suite or a commit-msg hook only delays
    the commit (a commit-msg hook alone ran over 2 minutes) and lets another lane's commit race
    in (bug B-events-commit-races-shared-main). The commit is therefore of the bytes that were
    checked, whatever a writer appends meanwhile (that line waits for the next door), and no
    other ddflow command waits for a hook. A commit that lands meanwhile is never reverted:
    this one is made again on top of it (`_commit_on_head`).

    No merge of ddflow's runs meanwhile either: the checkout's merge lock is held.

    Two doors would still move HEAD together, so the commit and the resetting of the shared
    index sit under a lock of their own (in the git directory) that only event-log commits
    wait for, ``wait_s`` seconds at most (20: under the 30 an append waits): a door that cannot get it leaves its lines, committed
    by the next door of the same lane (every door of a lane commits that lane's shard; under
    ``[log].commit_events_scope = all`` by whichever door comes next).

    ``only`` (shard file names) limits the shard commit to those shards. Blobs they name land
    first in a separate, lane-neutral commit, so the shard commit is self-contained in history
    but reverting it removes no blob another shard may also name
    (B-events-commit-sweeps-other-lanes-shards). Another lane's dirty shard stays on disk for
    its own door. None commits every dirty shard and its named blobs together as before."""
    repo = Path(repo)
    held = contextlib.ExitStack()
    try:  # a commit in the middle of a merge deletes its state, or commits it without its files
        held.enter_context(W.merge_lock(repo, wait_s))
    except W.LockUnknown as exc:
        return "", f"event log not committed: {exc}"
    except LockTimeout:
        return "", (
            "event log not committed: another merge or event-log commit ran in this checkout "
            f"for over {wait_s}s"
        )
    with held:
        return _commit_shards(repo, reason, template, hold=hold, wait_s=wait_s, only=only)


def _commit_shards(
    repo: Path, reason: str, template: str, *, hold, wait_s: float, only: frozenset[str] | None
) -> tuple[str, str]:
    """`commit_shards`, with the checkout's merge lock held."""
    hold = hold or contextlib.nullcontext
    git_dir = W.git(repo, "rev-parse", "--absolute-git-dir")
    held = contextlib.ExitStack()
    private = None
    if git_dir.ok and git_dir.out.strip():
        private = Path(git_dir.out.strip()) / "ddflow-eventcommit.index"
        try:  # only the wait for another door's commit is this note's; the append lock's is not
            held.enter_context(
                file_lock(Path(git_dir.out.strip()) / "ddflow-eventcommit.lock", wait_s)
            )
        except LockTimeout:
            return (
                "",
                f"event log not committed: another event-log commit ran for over {wait_s}s",
            )
    with held:
        if private is None:
            return "", "event log not committed: not a git repository"
        try:
            # before the shards are read: see `_commit_on_head`
            head = W.git(repo, "rev-parse", "-q", "--verify", "HEAD")
            if not head.ok and (head.code != 1 or head.unavailable):  # 1: no commit yet
                return "", f"event log not committed: git could not say what HEAD is: {head.err}"
            read_at = head.out if head.ok else ""
            early, message, taken, skipped = _read_plan(repo, reason, template, only, hold)
            if early is not None:
                return early
            everything = dict(taken)
            taken, why = _commit_scoped_blobs(repo, taken, only, private, message, read_at)
            if why:
                return "", why
            made, why = _commit_on_head(repo, taken, private, message, read_at)
            if why:
                # evidence that landed on its own still needs the index brought up to it
                landed = {p: d for p, d in everything.items() if p not in taken}
                late = _update_shared_index(repo, landed) if landed else ""
                return "", "; ".join(filter(None, [f"event log not committed: {why}", late]))
            # A merge begun by hand meanwhile did not change these paths (git refuses one over a
            # file that is uncommitted, or staged otherwise than HEAD), so it gets the lines too.
            late = _update_shared_index(repo, everything)
            skipped = "; ".join(filter(None, [skipped, made, late]))
            return W.rev(repo, "HEAD"), skipped
        finally:
            private.unlink(missing_ok=True)


#: How often the commit is made again because somebody else's landed first.
_REMADE = 5


def _signing(repo: Path) -> tuple[list[str], str]:
    """(the option that signs a commit where the project signs, why git could not say): never an
    unsigned commit where a signed one may be owed."""
    asked = W.git(repo, "config", "--type=bool", "commit.gpgsign")
    unset = asked.code == 1 and not asked.unavailable
    if not asked.ok and not unset:
        return [], f"git could not say whether commits are signed: {asked.err[-200:]}"
    return (["-S"] if asked.out == "true" else []), ""


def _changed_since(repo: Path, taken: dict[str, bytes], read_at: str, base: str) -> bool:
    """Did a commit after ``read_at`` change a file of ``taken``? True too when git cannot say."""
    if base == read_at:
        return False
    if not read_at:  # there was no commit yet, and now there is
        return True
    theirs = W.git(repo, "diff", "--name-only", "--no-renames", read_at, base, z=True).paths()
    return theirs is None or bool(set(theirs) & set(taken))


def _landed(repo: Path, made: str) -> bool | None:
    """Does HEAD hold the commit ``made``, perhaps under a later one? None: git cannot say."""
    r = W.git(repo, "merge-base", "--is-ancestor", made, "HEAD")
    return {0: True, 1: False}.get(r.code)


def _commit_on_head(
    repo: Path, taken: dict[str, bytes], index: Path, message: str, read_at: str
) -> tuple[str, str]:
    """Commit ``taken`` on top of HEAD: ``(note, why not)``. ``read_at`` is what HEAD was before
    those bytes were read: a commit since then that changed one of their files is newer than they
    are, so they are never laid over it.

    Not `git commit`: that takes its parents from ``MERGE_HEAD`` when a merge is open, and
    deletes the merge's state when it ends, so it would record somebody's merge without its
    files (Bf355bd43db). The commit is written with HEAD as its one parent and HEAD is moved to
    it only while it still is that parent; a commit that landed in between is kept, and this one
    is made again on top of it."""
    signing, why = _signing(repo)
    if why:
        return "", why
    note = ""
    for _ in range(_REMADE):
        base, built = _private_index(repo, taken, index)
        if built:
            return "", built
        if _changed_since(repo, taken, read_at, base):
            return "", "another commit changed the same shards; the next door commits these lines"
        if busy := _unfinished(index.parent):  # begun by hand since the shards were read
            return "", busy
        tree = W.git(repo, "write-tree", env={"GIT_INDEX_FILE": str(index)})
        if not tree.ok:
            return "", f"git could not write the tree: {tree.err[-200:]}"
        parent = ["-p", base] if base else []
        new = W.git(
            repo, "commit-tree", tree.out, *parent, *signing,
            "-m", message.strip(),
        )  # fmt: skip
        if not new.ok:
            return "", (new.err or new.out).strip()[-300:]
        moved = W.git(repo, "update-ref", "-m", "commit: event log", "HEAD", new.out, base)
        landed = moved.ok or _landed(repo, new.out)  # git may move HEAD and then run out of time
        if landed:
            return note, ""
        if landed is None:
            return "", (
                f"git did not say whether it was made ({new.out[:12]}): look at `git -C {repo} log`"
            )
        if W.rev(repo, "HEAD") == base:
            return "", (moved.err or moved.out).strip()[-300:]
        note = "a commit landed just before the event-log commit: it was made again on top of it"
    return "", f"other commits landed first {_REMADE} times"


def _commit_scoped_blobs(
    repo: Path,
    taken: dict[str, bytes],
    only: frozenset[str] | None,
    index: Path,
    message: str,
    read_at: str,
) -> tuple[dict[str, bytes], str]:
    """(shards left to commit, why not): scoped blobs first land without a lane's shard."""
    if only is None:
        return taken, ""
    neutral = {p: d for p, d in taken.items() if p.startswith(BLOBS + "/")}
    if not neutral:
        return taken, ""
    shards = {p: d for p, d in taken.items() if p not in neutral}
    why = _commit_neutral(repo, neutral, index, message + " (shared evidence)", read_at)
    return shards, why


def _commit_neutral(
    repo: Path, taken: dict[str, bytes], index: Path, message: str, read_at: str
) -> str:
    """Commit out-of-line evidence without a lane's shard, or return why it was not committed.

    Made as the following shard commit is (`_commit_on_head`: signed where the project signs, HEAD
    moved only from the commit it was made on); the next door can retry both with every source
    file still on disk. The shared index is brought up to it at once, also when the shard commit
    then fails, so no later door takes the committed blobs for loose ones."""
    _note, why = _commit_on_head(repo, taken, index, message, read_at)
    if why:
        return f"event log not committed: shared evidence: {why}"
    # Landed. An index that is still busy is no failure of it: the door brings the index up to both
    # commits at its end, and says so if it cannot.
    _update_shared_index(repo, taken)
    return ""


#: How often the shared index is asked for, and the pause before each new try.
_INDEX_TRIES = 20
_INDEX_PAUSE_S = 0.1


def _update_shared_index(repo: Path, taken: dict[str, bytes]) -> str:
    """Bring the shared index to the commit just made for the paths of ``taken``: "" or what is
    left to do. Until then it stages the lines' removal, which the next plain `git commit` would
    make, so a busy index is waited for and a failure is said."""
    for left in range(_INDEX_TRIES, 0, -1):
        done = W.git(repo, "reset", "-q", "--", *taken)
        if done.ok:
            return ""
        if left > 1:
            CLOCK.sleep(_INDEX_PAUSE_S)
    return (
        "a commit is made, but the index still holds its files as they were before it "
        f"({(done.err or done.out).strip()[-200:]}): run `git -C {repo} reset -q -- {EVENTS} "
        f"{BLOBS}` before anything is committed by hand"
    )


def _uncommitted_blob_note(paths: list[str], why: str) -> str:
    """Why these blobs remain on disk, naming the first few without an unbounded note."""
    if not paths:
        return ""
    named = ", ".join(paths[:_NAMED_ORPHANS]) + (", ..." if len(paths) > _NAMED_ORPHANS else "")
    return f"{len(paths)} blob(s) {why} left uncommitted: {named}"


def _read_plan(repo: Path, reason: str, template: str, only: frozenset[str] | None, hold) -> tuple:
    """(early answer, message, {path: bytes}, the note): the shards and blobs read once, each
    shard checked to hold whole lines. The early answer is the finished ``("", why)`` when
    there is nothing to commit or it must not be, else None.

    Only the reading of the shards is under ``hold``, the events lock every command waits
    for: git is asked outside it, `status` over a big tree takes seconds. A line appended
    after the listing is read with the rest; a shard that became dirty after it waits for
    the next door. The blobs are listed AFTER the read, so every blob a taken line names
    is in the listing."""

    def stop(why: str):
        return ("", why), "", {}, ""

    listed = uncommitted_shards(repo)
    if listed is None:
        return stop("event log not committed: git could not list .ddflow/events")
    if only is not None:
        listed = [rel for rel in listed if Path(rel).name in only]
    taken: dict[str, bytes] = {}
    left: list[str] = []
    with hold():
        for rel in listed:
            data = _read_whole(repo, rel)
            if data is None:
                left.append(rel)
            else:
                taken[rel] = data
    split = split_loose_blobs(repo)
    if split is None:
        return stop(
            "event log not committed: git could not list .ddflow/blobs, or a shard was unreadable"
        )
    named_loose, orphans = split  # only the NAMED half is ever taken
    orphans = _still_unnamed(repo, orphans, hold)
    if only is not None:
        named_loose = _of_taken(named_loose, taken)
    for rel in named_loose:
        try:
            taken[rel] = (repo / rel).read_bytes()
        except OSError:
            left.append(rel)
    refused = _refused(repo, taken)  # this commit runs no hooks, so it is its own door
    skipped = f"left out, being written or unreadable: {', '.join(left)}" if left else ""
    orphan_note = "; ".join(
        filter(None, [refused, _uncommitted_blob_note(orphans, "no event names")])
    )
    if not taken:
        # Only orphans left: the log itself is committed, so it is not "not committed".
        if skipped:
            return stop(
                "; ".join(filter(None, [f"event log not committed: {skipped}", orphan_note]))
            )
        return stop(orphan_note)
    skipped = "; ".join(filter(None, [skipped, orphan_note]))
    busy = _busy(repo)
    if busy:
        return stop(f"event log not committed: {busy}")
    off = _off_default(repo)
    if off:
        return stop(f"event log not committed: {off}")
    try:
        message = template.format(reason=reason)
    except (KeyError, IndexError, ValueError):
        message = f"events: {reason}"
    return None, message, taken, skipped


def _refused(repo: Path, taken: dict[str, bytes]) -> str:
    """Take out of ``taken`` each shard or evidence blob whose NEW lines hold what the commit
    check refuses (`[enforce].event_secrets`), with the blobs only a refused shard names, and
    say where: never the value (bug Bf712a904e0)."""
    mode = Config.load(repo).enforce.event_secrets
    if mode == "off":
        return ""
    found, gone = [], {}
    for rel in list(taken):
        old = W.git(repo, "cat-file", "blob", f"HEAD:{rel}", binary=True)  # text is stripped
        known = set(_lines(old.out_bytes or b"")) if old.ok else set()
        new = _lines(taken[rel])
        hits = [
            f"{rel}:{n} ({shape})"
            for n, line in enumerate(new, 1)
            if line.strip() and line not in known and (shape := line_hit(line))
        ]
        if hits:
            found += hits
            if mode == "block":
                gone[rel] = taken.pop(rel)
    if not found:
        return ""
    orphaned = _names(gone) - _still_named(repo, gone)
    for rel in [r for r in taken if r.startswith(BLOBS + "/") and Path(r).stem in orphaned]:
        del taken[rel]
    done = "left out" if mode == "block" else "committed with a warning"
    return f"{done}, a line looks like a credential: {', '.join(found[:_NAMED_ORPHANS])}"


def _still_named(repo: Path, gone: dict[str, bytes]) -> set[str]:
    """The blob digests a surviving event names: of every shard here, and of a refused shard
    what HEAD already holds. A blob one of them needs is not withheld."""
    files = {}
    for shard in (repo / EVENTS).glob("*.jsonl"):
        rel = f"{EVENTS}/{shard.name}"
        if rel in gone:
            old = W.git(repo, "cat-file", "blob", f"HEAD:{rel}", binary=True)
            files[rel] = old.out_bytes or b"" if old.ok else b""
        else:
            with contextlib.suppress(OSError):
                files[rel] = shard.read_bytes()
    return _names(files)


def _lines(data: bytes) -> list[str]:
    return data.decode("utf-8", errors="replace").splitlines()


def _names(files: dict[str, bytes]) -> set[str]:
    """The blob digests the shards among ``files`` name."""
    return {
        m.decode()
        for rel, data in files.items()
        if rel.endswith(".jsonl")
        for m in _NAMED.findall(data)
    }


def _still_unnamed(repo: Path, orphans: list[str], hold) -> list[str]:
    """``orphans`` that no shard names even after every writer that was inside its
    transaction has left it: a blob is written just before the event naming it, so one
    listed between the two only looks like nobody's."""
    if not orphans:
        return []
    with hold():
        pass  # a barrier, nothing more: the names are read outside the lock
    named = named_blobs(repo)
    if named is None:  # a shard could not be read: call none of them nobody's
        return []
    return [rel for rel in orphans if Path(rel).stem not in named]


def _of_taken(loose: list[str], taken: dict[str, bytes]) -> list[str]:
    """The loose blobs a TAKEN shard names: scoped evidence stays with this door, but lands in
    the neutral commit rather than becoming part of the lane's independently revertable shard."""
    theirs = _names(taken)
    return [rel for rel in loose if Path(rel).stem in theirs]


def _private_index(
    repo: Path, taken: dict[str, bytes], index: Path, *, onto: str = ""
) -> tuple[str, str]:
    """(the commit it is built on, why not): ``taken`` written into the private ``index`` on top
    of the commit HEAD names at this moment ("" for an unborn branch).

    The blobs are stored FIRST, one process each, and HEAD is read after them, so the span in
    which a commit made by someone else can be missed is the `read-tree`, one `update-index`
    and the start of the commit -- not a process per shard."""
    entries = []
    for rel, data in taken.items():
        blob = W.git(repo, "hash-object", "-w", "--stdin", input=data)
        if not blob.ok:
            return "", f"git could not store {rel}"
        entries.append(f"100644 {blob.out.strip()}\t{rel}\n")
    env = {"GIT_INDEX_FILE": str(index)}
    base = onto or W.rev(repo, "HEAD")
    loaded = W.git(repo, "read-tree", *([base] if base else ["--empty"]), env=env)
    if not loaded.ok:
        return base, f"git read-tree failed: {loaded.err[-200:]}"
    staged = W.git(repo, "update-index", "--add", "--index-info", input="".join(entries), env=env)
    if not staged.ok:
        return base, f"git could not stage the shards: {staged.err[-200:]}"
    return base, ""


def _read_whole(repo: Path, rel: str) -> bytes | None:
    """The shard's bytes when every line parses as a JSON object; None when it does not (a
    writer is mid-line) or cannot be read."""
    try:
        data = (Path(repo) / rel).read_bytes()
        text = data.decode("utf-8")
        ok = all(not ln.strip() or isinstance(json.loads(ln), dict) for ln in text.splitlines())
    except (OSError, ValueError):
        return None
    return data if ok else None


def branch_shards(repo: Path, base: str, branch: str) -> frozenset[str]:
    """File names of the event shards ``branch`` changes since it forked from ``base``; empty
    when git cannot tell (the caller then commits only its own shard, as it always did)."""
    r = W.git(repo, "diff", "--name-only", "-z", f"{base}...{branch}", "--", EVENTS)
    if not r.ok:
        return frozenset()
    return frozenset(Path(n).name for n in r.out.split("\0") if n.endswith(".jsonl"))


def commit_at(
    log, cfg, door: str, reason: str, *, also: frozenset[str] = frozenset()
) -> dict[str, str]:
    """`[log].commit_events` at one door (merge, complete, release, stop): the outcome
    fields to report. Never raises and never fails the caller: a refusal is a note.

    ``also`` names shards to take besides the lane's own under ``commit_events_scope = own``:
    the merge door passes the shards its branch changes, which git would otherwise refuse to
    overwrite while the primary holds them uncommitted (B6b7e47955e)."""
    if not cfg.log.commit_events or door not in cfg.log.commit_events_at:
        return {}
    try:
        # The append lock is held for the "whole" check and the staging only; the commit's
        # hooks run outside it (see `commit_shards`).
        own = frozenset({log.shard.name}) | also if cfg.log.commit_events_scope == "own" else None
        sha, note = commit_shards(
            log.root, reason, cfg.log.commit_events_message, hold=log.transaction, only=own
        )
    except Exception as e:
        return {"events_note": f"event log not committed: {e}"}
    return {**({"events_committed": sha} if sha else {}), **({"events_note": note} if note else {})}


def end_of_run(log, cfg, reason: str, door: str = "stop") -> dict[str, str]:
    """The agent's end-of-run step (DX-agent-end-commit): the stop door commit of the event
    shards, then — at that door alone — the note naming any OTHER file of the agent's still
    uncommitted in the primary working tree, with the exact command. A finished or parked
    agent used to leave its shard and its config edits dirty and untraced; the shards are
    committed and the rest is named. Never raises and never fails the caller."""
    out = dict(commit_at(log, cfg, door, reason))
    if door == "stop":
        note = dirty_files_note(log.root)
        if note:
            out["dirty_files"] = note
    return out
