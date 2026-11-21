"""Small facts and advice sentences of the crash-recovery scan (split from ``recovery``).

A directory with no ``.git`` is no worktree (B9954673d0e), and a worktree whose own config
holds a stale ``worktree.base_ref`` flag names its repair (the read of that value stays in
``recovery``). Kept apart so ``recovery`` stays
under the file-size limit (r-small-files); ``recovery`` imports these by name.
"""

from __future__ import annotations

from pathlib import Path

from .model import Recovery


def _no_git_entry(wt: Path) -> bool:
    """True when the directory holds no usable ``.git`` entry (a file or directory; a
    dangling symlink counts as none, git walks past it too): it is not a worktree, and
    ``git -C`` it would walk UP and answer for the repository above it (B9954673d0e). A
    ``.git`` FILE naming a missing gitdir is not this case: git refuses there, which the
    measure path already reports as "could not measure"."""
    return not (wt / ".git").exists()


def _note_no_git(rec: Recovery, wt: Path, held: bool) -> None:
    """Name a directory that is not a worktree and measure NOTHING of it. ``salvageable`` is
    None (unknown, never swept): its files were not looked at, and the parent repo's state
    must never stand in for them."""
    rec.dirty_files = 0
    rec.unmerged_commits = 0
    rec.salvageable = None
    rec.advice = (
        f"not a worktree (no .git): nothing measured, leave it. {wt} has no .git entry, so "
        f"git there would answer for the repository above it"
        + (f"; `ddflow release {rec.item}` clears the claim." if held else ".")
    )


def _note_stale_base_ref(rec: Recovery) -> None:
    """Append the stale base_ref remedy once every other sentence is set, so a clean,
    dirty or adopted tree each names the repair (kept out of `_measure` itself: the one
    branch is cheap, but it must not tip a measured function into a guard grade)."""
    if rec.stale_base_ref:
        rec.advice += (
            f" Its .ddflow/config.toml holds stale worktree.base_ref = "
            f"{rec.stale_base_ref!r} (a CLI flag, refused) — `ddflow recover --apply` "
            "repairs it to the default."
        )
