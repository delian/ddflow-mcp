"""A lane's merge that changes agent settings: the operator approves the content first, unless
ddflow wrote it (Q4287e32211). A person's own merge is their consent.

Ports and adapters: composes `services.agent_settings_record` and `adapters.git`; no new port."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters import git as G
from ...core import outcome as O
from ...core.digest import content_digest
from ...services import agent_settings as AS
from ...services import agent_settings_record as ASR
from ...services import identity as ID


def _brought(repo: Path, base: str, branch: str) -> dict[str, str]:
    """The settings ``branch`` changes since it left ``base``, by the digest of what it holds; ""
    for one it deletes. One that already says what ``base`` says is no change."""
    names = G.paths(repo, "diff", "--name-only", f"{base}...{branch}")
    if names is None:
        raise OSError(f"git could not say what {branch} changes")
    known = AS.guarded(repo, None)  # no home folder lies in a branch
    files = [f for f in names if AS.which(Path(repo) / f, known) is not None]
    now = {f: _content(repo, branch, f) for f in files}
    return {f: d for f, d in now.items() if d != _content(repo, base, f)}


def _content(repo: Path, ref: str, file: str) -> str:
    listed = G.run(repo, "ls-tree", "--name-only", ref, "--", file)
    if listed.ok and not listed.out.strip():
        return ""
    got = G.run(repo, "show", f"{ref}:{file}", binary=True)
    if not (listed.ok and got.ok):
        raise OSError(f"git could not read {file} of {ref}")
    return content_digest(got.out_bytes)


def unapproved_settings(repo: Path, wt: Any, item: str, agent: str) -> O.Outcome | None:
    """Why this branch may not land yet, or None. A person's merge settles what it brings."""
    try:
        brought = _brought(Path(repo), wt.base, wt.branch)
        if not brought:
            return None
        if not ID.agent_marker(agent):
            ASR.settle(repo, brought)
            return None
        held = ASR.unsettled(repo, brought)
    except ASR.SOFT as exc:
        why = f"cannot tell whether the agent settings {wt.branch} changes were approved: {exc}"
    else:
        if not held:
            return None
        gone = [f for f in held if not brought[f]]
        why = (
            f"{wt.branch} changes agent settings nobody approved: {', '.join(held)}. In the item's "
            "worktree run `ddflow agent-settings FILE --from FILE --approval request` for each; the "
            "operator sees the change, and the approval covers exactly that content"
            + (f". Deleting one ({', '.join(gone)}) is a person's merge" if gone else "")
        )
    why = f"cannot merge {item}: {why}. Nothing was merged."
    return O.refused("worktree.merged", why, id=item, sha="", dirty=[])
