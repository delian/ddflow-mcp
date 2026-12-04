"""The one place git is run (D-unify: one process layer).

``run(repo, *args)`` is the single way to start ``git -C <repo> ...``: stdin detached
(through `proc.run`), a default timeout, ``LC_ALL=C`` so messages callers match on do not
depend on the operator's locale, and a result that is NEVER an exception for "git could
not run": a missing git or a timeout is a `GitResult` whose ``unavailable`` is true, so a
caller cannot mistake "could not tell" for "nothing there" without the test that says so.

Three shapes of output, one function: text (default, ``out``/``err`` stripped and decoded
with ``errors``); ``binary=True`` (``out_bytes`` holds stdout untouched); ``z=True``
(``-z`` inserted before the pathspec and ``paths()`` reads NUL-separated names as the
filesystem spells them).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import fs as _fs
from . import fsio
from . import proc as P
from .ports import port


@port
@runtime_checkable
class Git(Protocol):
    """Every git call, as a value rather than an exception where the exit code is the answer.

    Home: `ddflow.adapters.git` (compat re-export `ddflow.infra.git`). Single adapter.
    """

    def run(self, repo: Path | str, *args: str, **kwargs: Any) -> Any:
        """`git -C repo *args`; a `GitResult` (`ok`, `unavailable`, `timed_out`)."""

    def paths(self, repo: Path | str, *args: str, **kwargs: Any) -> list[str] | None:
        """NUL-separated names as the filesystem spells them; None when git could not tell."""

    def unmerged(self, repo: Path | str, timeout: float | None = None) -> list[str] | None:
        """The unmerged paths of an in-progress merge; None when git could not answer."""

    def files(self, repo: Path | str, *args: str, **kwargs: Any) -> list[str] | None:
        """A work tree's files, `-z` exact; None when git could not list them."""

    def status(self, repo: Path | str, *args: str, **kwargs: Any) -> list[StatusEntry] | None:
        """`git status --porcelain -z` parsed; None when git failed."""

    def status_run(self, repo: Path | str, *args: str, **kwargs: Any) -> GitResult:
        """The `git status --porcelain -z` call; see `status`."""

    def head_commit(self, repo: Path | str) -> str:
        """The HEAD commit; "" when git cannot say."""

    def commit_of(self, repo: Path | str, rev: str, **kwargs: Any) -> str:
        """`rev` as a commit id; "" when it names none."""

    def branch_tip_aheads(self, repo: Path | str, base: str) -> dict[str, int]:
        """Commits ahead of `base` per local branch-tip object id."""

    def commits_ahead(self, repo: Path | str, base: str, head: str, **kwargs: Any) -> int:
        """Commits of `head` that `base` lacks; -1 when it could not be told."""

    def commits_missing_from(self, repo: Path | str, shas: list[str], base: str) -> set[str] | None:
        """Which of `shas` the `base` lacks; None when git refused."""

    def is_ancestor(self, repo: Path | str, sha: str, base: str, **kwargs: Any) -> bool | None:
        """Is `sha` reachable from `base`? None when git could not tell."""

    def changed_paths(self, repo: Path | str, old: str, new: str, **kwargs: Any) -> list[str]:
        """The paths that differ between two commits, renames as two."""

    def bundle_create(self, repo: Path | str, dest: Path, ref: str, **kwargs: Any) -> None:
        """Write a bundle of `ref` to `dest`."""

    def bundle_heads(self, bundle: Path, **kwargs: Any) -> list[str]:
        """The refs a bundle carries, tags too, without its HEAD line."""


#: Seconds a git call may run unless the caller says otherwise.
GIT_TIMEOUT = P.TIMEOUTS["git"]
#: Seconds a quick probe of the environment may run (`rev-parse`, `config`, a trailer parse).
PROBE_TIMEOUT = P.TIMEOUTS["probe"]
#: Seconds a path listing (`git_paths`) may run.
LISTING_TIMEOUT = P.TIMEOUTS["git_listing"]

#: `GitResult.code` of a git that never produced an exit status (missing, or timed out).
UNAVAILABLE = -1


class GitError(RuntimeError):
    #: Read by `core.outcome.declared_exit`: a git failure is a failure, not a bug (the
    #: value of `ddflow.core.outcome.FAIL`, spelled here because adapters cannot import core).
    exit_code = 1


@dataclass
class GitResult:
    code: int
    out: str
    err: str
    #: False when a precondition refused the merge before git tried it (the target is
    #: missing, checked out elsewhere, or a merge is in progress): the item's own branch
    #: was not judged, so it is not a failed merge of that branch.
    attempted: bool = True
    #: Raw stdout, set by ``binary=True`` / ``z=True``; None when the call did not ask for
    #: it, so `paths()` cannot read a text call as empty.
    out_bytes: bytes | None = None
    #: git did not run to an exit status: not installed, or killed at its timeout.
    unavailable: bool = False
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0

    def text(self) -> str:
        return (self.out or self.err).strip()

    def paths(self) -> list[str] | None:
        """The NUL separated names in ``out_bytes`` as the filesystem spells them; None when
        git failed -- "could not tell", never "no paths"."""
        if not self.ok or self.out_bytes is None:
            return None
        return [os.fsdecode(x) for x in self.out_bytes.split(b"\0") if x]


def _decode(raw: bytes | str | None, errors: str) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return raw.decode("utf-8", errors)


def run(
    repo: Path | str,
    *args: str,
    timeout: float | None = GIT_TIMEOUT,
    z: bool = False,
    binary: bool = False,
    input: bytes | str | None = None,
    check: bool = False,
    env: dict[str, str] | None = None,
    errors: str = "replace",
) -> GitResult:
    """``git -C repo *args`` as a `GitResult`; see the module docstring.

    ``z`` adds ``-z`` before a ``--`` in ``args`` (or at the end) and implies ``binary``.
    ``input`` is fed to stdin (bytes, or text encoded as UTF-8). With ``check`` a non-zero
    exit raises `GitError`; an unavailable git always counts as non-zero.
    """
    argv = list(args)
    if z:
        at = argv.index("--") if "--" in argv else len(argv)
        argv.insert(at, "-z")
    raw = binary or z
    stdin = input.encode() if isinstance(input, str) else input
    child_env = {**os.environ, **(env or {}), "LC_ALL": "C"}
    try:
        p = P.run(
            ["git", "-C", str(repo), *argv],
            capture_output=True,
            input=stdin,
            timeout=timeout,
            env=child_env,
        )
    except P.TimeoutExpired as exc:
        res = GitResult(
            UNAVAILABLE,
            "",
            f"git {' '.join(args)} timed out after {timeout}s",
            out_bytes=exc.stdout if raw and isinstance(exc.stdout, bytes) else None,
            unavailable=True,
            timed_out=True,
        )
    except OSError as exc:
        res = GitResult(UNAVAILABLE, "", f"git could not run: {exc}", unavailable=True)
    else:
        out = p.stdout or b""
        res = GitResult(
            p.returncode,
            _decode(out, "replace" if raw else errors).strip(),
            _decode(p.stderr, "replace" if raw else errors).strip(),
            out_bytes=out if raw else None,
        )
    if check and not res.ok:
        raise GitError(f"git {' '.join(args)} failed ({res.code}): {res.err or res.out}")
    return res


def paths(
    repo: Path | str, *args: str, timeout: float | None = LISTING_TIMEOUT
) -> list[str] | None:
    """File paths git lists, EXACTLY as the filesystem names them; None if git failed.

    The one way a path listing is read: None means "could not tell", never "no paths".
    Adds `-z` and reads BYTES so a non-ASCII or non-UTF-8 name round-trips (git C-quotes
    one without `-z`; strict text decoding rewrote `\\r` and raised on one byte) -- three
    callers broke this way, hence one helper rather than three.
    """
    return run(repo, *args, z=True, timeout=timeout).paths()


#: The name this helper had before the queries were named; imports of it keep working.
git_paths = paths


def files(
    repo: Path | str,
    kind: str = "all",
    *,
    exclude: tuple[str, ...] = (),
    pathspec: tuple[str, ...] = (),
    literal: bool = False,
    timeout: float | None = LISTING_TIMEOUT,
) -> list[str] | None:
    """The files of a work tree, ``-z`` exact; None when git could not list them.

    ``kind`` is ``"tracked"``, ``"untracked"`` or ``"all"``. ``exclude`` are pathspecs
    (such as `core.bookkeeping.STATE_EXCLUDE`); ``pathspec`` narrows the listing; ``literal``
    reads ``pathspec`` as names, not globs.
    """
    if literal and exclude:
        raise ValueError("literal pathspecs would read an exclude pathspec as a file name")
    if kind not in _FILE_KINDS:
        raise ValueError(f"unknown kind of file listing {kind!r}; expected one of {_FILE_KINDS}")
    args = ["--literal-pathspecs"] if literal else []
    args += ["ls-files", *_FILE_KINDS[kind]]
    if pathspec or exclude:
        args += ["--", *(pathspec or (".",)), *exclude]
    return paths(repo, *args, timeout=timeout)


_FILE_KINDS: dict[str, tuple[str, ...]] = {
    "tracked": ("--cached",),
    "untracked": ("--others", "--exclude-standard"),
    "all": ("--cached", "--others", "--exclude-standard"),
}

#: Both columns of `git status --porcelain` that mark a path as unmerged.
_UNMERGED_XY = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


@dataclass(frozen=True)
class StatusEntry:
    """One `git status --porcelain -z` record: two status columns and the path(s)."""

    xy: str
    path: str
    #: The source of a rename or copy; "" for every other entry.
    orig: str = ""

    @property
    def untracked(self) -> bool:
        return self.xy == "??"

    @property
    def ignored(self) -> bool:
        return self.xy == "!!"

    @property
    def unmerged(self) -> bool:
        return self.xy in _UNMERGED_XY

    @property
    def paths(self) -> tuple[str, ...]:
        """Every path the entry names: a rename is BOTH its old and its new path."""
        return (self.path, self.orig) if self.orig else (self.path,)

    def line(self) -> str:
        """The entry as porcelain text, names as the filesystem spells them (not C-quoted)."""
        return f"{self.xy} {self.orig} -> {self.path}" if self.orig else f"{self.xy} {self.path}"


def status_run(
    repo: Path | str,
    *pathspec: str,
    untracked: str = "normal",
    ignored: str = "",
    timeout: float | None = GIT_TIMEOUT,
) -> GitResult:
    """The `git status --porcelain -z` call itself (`parse_status` reads it; `status` does
    both). ``untracked`` is git's ``--untracked-files`` mode; ``ignored`` its ``--ignored``
    mode ("" leaves ignored files out); ``pathspec`` narrows the status.
    """
    argv = ["status", "--porcelain", f"--untracked-files={untracked}"]
    if ignored:
        argv.append(f"--ignored={ignored}")
    if pathspec:
        argv += ["--", *pathspec]
    return run(repo, *argv, z=True, timeout=timeout)


def parse_status(r: GitResult) -> list[StatusEntry] | None:
    """The entries of a `status_run` result, names as the filesystem spells them; None
    when git failed -- "could not tell", never "nothing changed"."""
    if not r.ok or r.out_bytes is None:
        return None
    records = [os.fsdecode(x) for x in r.out_bytes.split(b"\0")]
    if records and records[-1] == "":
        records.pop()
    out: list[StatusEntry] = []
    i = 0
    while i < len(records):
        rec = records[i]
        i += 1
        xy, path = rec[:2], rec[3:]
        orig = ""
        if "R" in xy or "C" in xy:  # `-z` puts the source path in the NEXT record
            if i < len(records):
                orig = records[i]
            i += 1
        if path:
            out.append(StatusEntry(xy, path, orig))
    return out


def status(
    repo: Path | str,
    *pathspec: str,
    untracked: str = "normal",
    ignored: str = "",
    timeout: float | None = GIT_TIMEOUT,
) -> list[StatusEntry] | None:
    """`git status --porcelain -z` parsed (see `status_run`); None when git failed."""
    r = status_run(repo, *pathspec, untracked=untracked, ignored=ignored, timeout=timeout)
    return parse_status(r)


def unmerged(repo: Path | str, timeout: float | None = LISTING_TIMEOUT) -> list[str] | None:
    """The paths a merge left unmerged, ``-z`` exact; None when git could not list them."""
    return paths(repo, "diff", "--name-only", "--diff-filter=U", timeout=timeout)


def real_path(path: Path | str) -> str:
    """``path`` with its symlinks followed, as git spells a worktree. Never raises on a
    symlink loop, which `Path.resolve` does on Python 3.11 and 3.12."""
    return os.path.realpath(str(path))


def branch_tip_aheads(repo: Path | str, base: str) -> dict[str, int]:
    """Commits ahead of ``base`` per local branch-tip object id, one `for-each-ref`.

    The base is resolved to a commit first (git ends the ``%(ahead-behind:...)`` atom at
    the first `)`); empty when git could not answer, or has no ``ahead-behind`` atom."""
    target = base
    if base:
        resolved = run(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        if resolved.ok:
            target = resolved.out
    r = run(repo, "for-each-ref", f"--format=%(objectname) %(ahead-behind:{target})", "refs/heads")
    out: dict[str, int] = {}
    if r.ok:
        for line in r.out.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[1].isdigit():  # noqa: PLR2004 -- oid ahead behind
                out[parts[0]] = int(parts[1])
    return out


def head_commit(path: Path | str) -> str:
    """The HEAD commit of the tree at ``path``; "" when git cannot say."""
    r = run(path, "rev-parse", "--verify", "--quiet", "HEAD")
    return r.out if r.ok else ""


def commits_ahead(
    repo: Path | str, base: str, head: str, *, timeout: float | None = GIT_TIMEOUT
) -> int:
    """Commits of ``head`` that ``base`` lacks; -1 when it could not be told."""
    r = run(repo, "rev-list", "--count", f"{base}..{head}", timeout=timeout)
    return int(r.out) if r.ok and r.out.isdigit() else -1


def commits_missing_from(repo: Path | str, shas: list[str], base: str) -> set[str] | None:
    """Which of ``shas`` the ``base`` lacks; None when git refused (an unknown object)."""
    r = run(repo, "rev-list", "--no-walk", *shas, f"^{base}", "--")
    return set(r.out.split()) if r.ok else None


def is_ancestor(
    repo: Path | str, sha: str, base: str, *, timeout: float | None = GIT_TIMEOUT
) -> bool | None:
    """Is ``sha`` reachable from ``base``? None when git could not tell."""
    r = run(repo, "merge-base", "--is-ancestor", sha, base, timeout=timeout)
    return r.ok if r.code in (0, 1) else None


def tree_entries(repo: Path | str, rev: str, *, timeout: float | None = GIT_TIMEOUT) -> list:
    """(mode, sha, path, size) of every entry of ``rev``, exact names; a gitlink has size
    0. Raises `GitError`."""
    raw = run(repo, "ls-tree", "-r", "-l", rev, z=True, timeout=timeout, check=True).out_bytes
    out = []
    for rec in (raw or b"").split(b"\0"):
        if rec:
            meta, _, path = rec.partition(b"\t")
            mode, kind, sha, size = meta.split()
            count = int(size) if kind == b"blob" else 0
            out.append((mode.decode(), sha.decode(), os.fsdecode(path), count))
    return out


def read_blobs(
    repo: Path | str, shas: list[str], *, timeout: float | None = GIT_TIMEOUT
) -> dict[str, bytes]:
    """The content of each blob by one ``cat-file --batch``. Raises `GitError`."""
    if not shas:
        return {}
    feed = "\n".join(shas) + "\n"
    r = run(repo, "cat-file", "--batch", input=feed, binary=True, timeout=timeout, check=True)
    data, got, i = r.out_bytes or b"", {}, 0
    while i < len(data):
        nl = data.index(b"\n", i)
        sha, _kind, size = data[i:nl].decode().split()
        got[sha] = data[nl + 1 : nl + 1 + int(size)]
        i = nl + 1 + int(size) + 1
    return got


def commit_of(repo: Path | str, rev: str, *, timeout: float | None = GIT_TIMEOUT) -> str:
    """``rev`` as a commit id; "" when it names none."""
    r = run(repo, "rev-parse", "--verify", f"{rev}^{{commit}}", timeout=timeout)
    return r.out if r.ok else ""


def rewrite_tree(
    repo: Path | str,
    rev: str,
    *,
    drop: list[str] | None = None,
    add: list[tuple[str, str, str]] | None = None,
    timeout: float | None = GIT_TIMEOUT,
) -> str:
    """The id of ``rev``'s tree minus the paths ``drop`` plus ``add`` ((mode, sha, path)), built
    in a private index: no checkout, the real index untouched. Raises `GitError`."""
    with fsio.scratch_dir("ddflow-idx-") as d:
        kw: dict = {"env": {"GIT_INDEX_FILE": str(d / "index")}, "timeout": timeout, "check": True}
        run(repo, "read-tree", rev, **kw)
        if drop:
            names = b"".join(os.fsencode(p) + b"\0" for p in drop)
            run(repo, "update-index", "--force-remove", "-z", "--stdin", input=names, **kw)
        if add:
            lines = b"".join(f"{m} {sha}\t".encode() + os.fsencode(p) + b"\0" for m, sha, p in add)
            run(repo, "update-index", "--add", "-z", "--index-info", input=lines, **kw)
        return run(repo, "write-tree", **kw).out


def commit_tree(
    repo: Path | str,
    tree: str,
    message: str,
    *,
    parent: str = "",
    env: dict[str, str] | None = None,
    timeout: float | None = GIT_TIMEOUT,
) -> str:
    """A commit of ``tree`` with no working tree involved. Raises `GitError`."""
    args = ["commit-tree", tree, "-m", message, *(["-p", parent] if parent else [])]
    return run(repo, *args, env=env, timeout=timeout, check=True).out


def set_ref(repo: Path | str, ref: str, sha: str, *, timeout: float | None = GIT_TIMEOUT) -> None:
    """Point ``ref`` at ``sha``. Raises `GitError`."""
    run(repo, "update-ref", ref, sha, timeout=timeout, check=True)


def delete_ref(repo: Path | str, ref: str, *, timeout: float | None = GIT_TIMEOUT) -> bool:
    """Drop ``ref``; False when git would not."""
    return run(repo, "update-ref", "-d", ref, timeout=timeout).ok


def bundle_create(
    repo: Path | str, dest: Path, ref: str, *, timeout: float | None = GIT_TIMEOUT
) -> None:
    """Write a bundle of ``ref`` to ``dest``. Raises `GitError`."""
    run(repo, "bundle", "create", "-q", str(dest), ref, timeout=timeout, check=True)


def bundle_heads(bundle: Path, *, timeout: float | None = GIT_TIMEOUT) -> list[str]:
    """The refs a bundle file carries, tags too, without its HEAD line. Raises `GitError`."""
    out = run(bundle.parent, "bundle", "list-heads", str(bundle), timeout=timeout, check=True).out
    refs = [line.split()[1] for line in out.splitlines() if len(line.split()) > 1]
    return [r for r in refs if r != "HEAD"]


def fetch_untrusted(
    repo: Path | str,
    source: Path,
    ref: str,
    dest: str,
    *,
    timeout: float | None = GIT_TIMEOUT,
) -> None:
    """Fetch ``ref`` of a local bundle or repository into ``dest``: malformed objects refused,
    no tags, no submodules, no FETCH_HEAD, no transport but a file. Raises `GitError`."""
    args = ["-c", "transfer.fsckObjects=true", "fetch", "--no-tags", "--no-write-fetch-head"]
    args += ["--no-recurse-submodules", "-q", str(source), f"+{ref}:{dest}"]
    env = {"GIT_ALLOW_PROTOCOL": "file"}
    run(repo, *args, env=env, timeout=timeout, check=True)


def _review_patch(
    tree: Path, head: str, pathspec: tuple[str, ...], env: dict[str, str] | None = None
) -> GitResult:
    return run(
        tree,
        "diff",
        "--binary",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        head,
        *pathspec,
        binary=True,
        env=env,
    )


def capture_review_edits(
    tree: Path, head: str, *, include_untracked: bool, exclude: tuple[str, ...]
) -> GitResult:
    """Capture one overlay, including non-ignored new files when the diff would show them."""
    pathspec = ("--", ".", *(f":(exclude){path}" for path in exclude))
    if not include_untracked:
        return _review_patch(tree, head, pathspec)
    untracked = run(tree, "ls-files", "--others", "--exclude-standard", *pathspec, z=True)
    if not untracked.ok:
        return untracked
    if not untracked.out_bytes:
        return _review_patch(tree, head, pathspec)
    # Register additions in a private index so the author's next commit is unaffected.
    with fsio.scratch_dir("ddflow-review-index-") as tmp:
        index = tmp / "index"
        env = {"GIT_INDEX_FILE": str(index)}
        original = run(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
        if not original.ok:
            return original
        try:
            _fs.DEFAULT.copy_file(original.out, index)
        except FileNotFoundError:
            initial = run(tree, "read-tree", head, env=env)
            if not initial.ok:
                return initial
        except OSError as exc:
            return GitResult(1, "", f"could not copy the Git index: {exc}")
        added = run(
            tree,
            "--literal-pathspecs",
            "-c",
            "core.splitIndex=false",
            "add",
            "-N",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            env=env,
            input=untracked.out_bytes,
        )
        if not added.ok:
            return added
        return _review_patch(tree, head, pathspec, env)


def apply_review_edits(tree: Path, edits: bytes, *, timeout: float) -> GitResult:
    """Apply the captured binary overlay to a snapshot's index and working tree."""
    return run(tree, "apply", "--index", "--whitespace=nowarn", "-", input=edits, timeout=timeout)


def prepare_review_submodule(
    snapshot: Path, source: Path, dest: Path, revision: str, remaining: Callable[[], float]
) -> str | None:
    """Clone the validated local source at the gitlink revision within the remaining budget."""
    commands = (
        (
            snapshot,
            ("clone", "--local", "--no-hardlinks", "--no-checkout", "--", str(source), str(dest)),
        ),
        (dest, ("checkout", "--quiet", "--detach", revision)),
    )
    for cwd, args in commands:
        if (timeout := remaining()) <= 0:
            return "timed out initializing the review snapshot"
        result = run(
            cwd,
            *args,
            timeout=timeout,
            env={"GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"},
        )
        if not result.ok:
            return result.err or result.out
    return None


def span_bytes(repo: Path | str, span: str, *, timeout: float | None = GIT_TIMEOUT) -> int:
    """Disk size of the objects a revision range adds. Raises `GitError`."""
    r = run(repo, "rev-list", "--objects", "--disk-usage", span, timeout=timeout, check=True)
    return int(r.out)


def changed_paths(
    repo: Path | str, old: str, new: str, *, timeout: float | None = GIT_TIMEOUT
) -> list[str]:
    """The paths that differ between two commits, renames as two. Raises `GitError`."""
    args = ("diff", "--name-only", "--no-renames", old, new)
    return run(repo, *args, z=True, timeout=timeout, check=True).paths() or []


def init_repo(path: Path | str) -> bool:
    """Make ``path`` a git repository; False when git could not."""
    return run(path, "init", "-q").ok
