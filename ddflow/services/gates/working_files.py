"""The blob ids of working files, asked of git without writing to the store. Read by `evidence`,
which names a tree by its content.

Ports and adapters: git only, through `infra.worktree`."""

from __future__ import annotations

from pathlib import Path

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
