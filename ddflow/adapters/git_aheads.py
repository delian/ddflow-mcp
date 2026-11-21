"""The by-name ahead counts of local branches: one `for-each-ref`, a git read like any other.

It lives in an adapter module beside `git_submodules`, not in `infra.gitbatch`: a `run` call
made from `ddflow.infra` is a `program git` site outside the adapter in the interface census
(`archifaces`), and `adapters.git` itself is at its size limit.
"""

from __future__ import annotations

from pathlib import Path

from . import git as G

_NAME_AHEAD_BEHIND = 3  # `<refname> <ahead> <behind>`


def branch_aheads(repo: Path | str, base: str) -> dict[str, int]:
    """Commits ahead of ``base`` per local branch NAME, one `for-each-ref` (the by-name twin of
    `branch_tip_aheads`, for a caller that holds branch names, not tips). Empty when git could
    not answer or has no ``ahead-behind`` atom: the caller then asks per branch."""
    target = base
    if base:
        resolved = G.run(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
        if resolved.ok:
            target = resolved.out
    r = G.run(repo, "for-each-ref", f"--format=%(refname) %(ahead-behind:{target})", "refs/heads")
    out: dict[str, int] = {}
    if r.ok:
        for line in r.out.splitlines():
            parts = line.split()
            if len(parts) == _NAME_AHEAD_BEHIND and parts[1].isdigit():
                out[parts[0].removeprefix("refs/heads/")] = int(parts[1])
    return out
