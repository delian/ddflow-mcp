"""What git can say of a working copy without writing to the store: which tracked files changed, and
the blob ids of files. Read by `evidence`, which names a tree by its content.

Ports and adapters: git only, through `infra.git` and `infra.worktree`."""

from __future__ import annotations

from pathlib import Path

from ...infra import git as GIT
from ...infra import worktree as W

#: Paths per `git hash-object` call.
HASH_BATCH = 200


def hash_ids(cwd: Path, paths: list[str]) -> list[str] | None:
    """Blob ids of ``paths``, in order, without writing objects; None when git failed or
    answered with a different count.

    `git hash-object` WITHOUT `-w` computes ids and writes nothing, so this stays an
    observation. `--`: a file named `-w` is a path, never the option that WRITES the object
    (Bc63747e0a4). A short or long reply is never zipped: `zip` would truncate it, pairing
    hashes with the wrong paths into a fingerprint that looks plausible and means nothing.
    """
    ids: list[str] = []
    for i in range(0, len(paths), HASH_BATCH):
        chunk = paths[i : i + HASH_BATCH]
        r = W.git(cwd, "hash-object", "--", *chunk)
        got = r.out.splitlines()
        if not r.ok or len(got) != len(chunk):
            return None
        ids += got
    return ids


def changed_files(root: Path) -> list[str] | None:
    """Tracked files whose working copy may differ from the index; None when git cannot say.

    `git diff` reads the old content, so one missing blob fails it (Bf2ef1ebd82). `diff-files`
    compares only what the index knows of each file: it can name one that did not change, whose
    hash is then the one the index holds."""
    exact = GIT.run(root, "diff", "--name-only", "-z", "--no-renames", binary=True).paths()
    return (
        exact
        if exact is not None
        else GIT.run(root, "diff-files", "--name-only", "-z", binary=True).paths()
    )
