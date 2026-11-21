"""The lease check and the commit-time gates that read a lease from the event log."""

from __future__ import annotations

import os
import time
from pathlib import Path

from ...adapters import git as G
from ...config import Config
from ...core.admission import new_file_globs
from ...core.bookkeeping import SELF_MANAGED
from ...core.flow import env_chain
from ...core.globs import inside as path_in_glob
from ...core.model import Lease, fold
from ...core.outcome import FAIL, OK, Verdict
from ...core.schedule import is_shared, shared_globs
from ...infra import proc as P
from ...infra import worktree as W
from ...infra.log import EventLog
from .. import changes as CH
from .. import complexity_budget as CB
from .. import enforce_contested as EC
from .. import leases
from .. import pins_written as PW
from .. import upgrade_written as UW
from ..leaseclock import localize
from .leasecheck_messages import (  # noqa: F401  (the names this module's callers and tests still read here)
    _add_globs_arg,
    _derived_identity_lines,
    _lapsed_lines,
    _uncovered_message,
)
from .staged import (
    _UNKNOWN_STAGED,
    _committing_tree,
    _index_blob,
    _index_tree,
    staged_bytes,
    staged_paths,
)

_MERGE_FILE_TAIL_CHARS = 6  # git mkstemp writes exactly six ASCII random characters


def _git_merge_temp(path: str) -> bool:
    """``git merge``'s own transient working-directory temp file, not work.

    A custom merge driver (`pinsregen`) makes git write the ancestor/ours/theirs
    blobs as ``.merge_file_XXXXXX`` temp files in the tree it is merging in; a
    concurrent ``git add -A`` stages them and then they vanish as git finishes,
    leaving an 'AD' index entry no lease covers (B-merge-driver-temp-staged). Down
    here it is refused as outside the lease, with a remedy to widen the globs to the
    temp names -- widening nothing real. Git cleans these files up itself, so they
    are never a commit the agent made and never belong to a lease.

    The name alone is not enough: git's ``mkstemp`` turns the ``XXXXXX`` tail into
    exactly six ASCII random characters, so the match is ``.merge_file_`` followed by six
    alphanumerics, ASCII-only (``isascii``: ``isalnum`` alone would also match a real
    Unicode name like ``.merge_file_\u03a9\u00e9\u00e9\u00e9\u00e9\u00e9``). A real
    ``.merge_file_payload`` at the tree root does not match and is still refused outside
    its lease (a broad prefix would wave it straight through).
    """
    name = path.rsplit("/", 1)[-1]
    tail = name[len(".merge_file_") :]
    return (
        name.startswith(".merge_file_")
        and len(tail) == _MERGE_FILE_TAIL_CHARS
        and tail.isascii()
        and tail.isalnum()
    )


def _not_work(path: str) -> bool:
    """A staged path the lease check waves through: ddflow's own output, or git's
    transient merge temp file. Keeping one predicate here (rather than a second
    comprehension in `_check_lease`) holds `_check_lease` under the complexity
    budget `tests/test_architecture_guards.py` ratchets."""
    return any(path.startswith(prefix) for prefix in SELF_MANAGED) or _git_merge_temp(path)


def _unstage_git_temp(repo: Path, staged: list[str]) -> list[str]:
    """Unstage git's transient ``.merge_file_XXXXXX`` files before the commit.

    Returns the temp paths whose ``git reset`` did not take. ``_not_work`` waves temp
    files past the lease check, but a filter alone leaves the 'AD' entry staged and the
    commit writes the transient blob into history -- the thing the bug says must not
    happen. Git cleans the file up itself, so dropping the index entry speaks to nothing
    the agent made and stages nothing of the agent's. A path that could not be dropped is
    the one case that must NOT be waived: the caller keeps it in ``paths``, so the lease
    check refuses it (fail-closed) instead of silently committing the transient blob.

    ``git reset HEAD -- <path>``, not ``git rm --cached``: a tracked path that happens to
    match (a real ``.merge_file_123456`` committed elsewhere) must be restored to its
    ``HEAD`` version, not deleted from the index -- ``rm --cached`` would stage the file's
    removal and let the commit delete a tracked file.
    """
    stuck: list[str] = []
    for name in (p for p in staged if _git_merge_temp(p)):
        if not G.run(_index_tree(repo), "reset", "HEAD", "--", name).ok:
            stuck.append(name)
    return stuck


def _made_tree(repo: Path, lease: Lease) -> Path | None:
    """The tree ``lease`` made, resolved; None for a lease with no tree."""
    return W.load_path(repo, lease.worktree).resolve() if lease.worktree else None


def _counts_as_mine(
    repo: Path, lease: Lease, me: str, here: Path | None, bound: bool = False
) -> bool:
    """A lease is "mine" if I hold it, OR if it created the very tree this commit is
    happening in. The second test is the robust one: the hook runs inside a worktree,
    and the lease that produced that worktree is the relevant claim no matter which
    process id or identity string made it.

    ``bound``: this commit's tree is some live lease's own. Then my lease bound to a
    DIFFERENT tree is that item's, not this commit's: counting it listed the other item's
    files under "You hold" and let them through from the wrong tree (Bc57d0b031a,
    B9929ecb6ea). A lease of mine with no tree of its own still covers it."""
    leased_tree = W.load_path(repo, lease.worktree) if lease.worktree else None
    if here and leased_tree and leased_tree.resolve() == here:
        return True
    return lease.holder == me and not (bound and leased_tree)


def _tree_bound(repo: Path, state, cfg: Config, here: Path | None, now: float) -> bool:
    """Is ``here`` the tree some lease created -- live or lapsed, finished item or not (its
    holder's other items are no more this tree's for either)?"""
    if here is None:
        return False
    held = [*state.active_leases(now, cfg.lease.grace_s).values()]
    held += state.expired_leases(now, cfg.lease.grace_s).values()
    return any(lz.worktree and W.load_path(repo, lz.worktree).resolve() == here for lz in held)


def _merged_in(tree: Path) -> str:
    """The one commit being merged into ``tree``'s HEAD, or "" when not exactly one.

    MERGE_HEAD where `git commit` concludes a merge, and at `git merge`'s commit-msg
    stage. At its pre-merge-commit stage MERGE_HEAD is not written yet, and git exports
    the merged commit as ``GITHEAD_<sha>`` instead (probed, git 2.43). An octopus merge
    names several, and gets no answer. A squash has neither: `ddflow merge` names the
    squashed commit in ``DDFLOW_SQUASH_OF`` for the commit it makes.

    All three are the committer's to set, like `--no-verify` is: this is a check on
    agents following the workflow, not a barrier (module docstring). Forging one buys
    nothing `--no-verify` does not, and the exactness test below still has to hold.
    """
    r = W.git(tree, "rev-parse", "--git-path", "MERGE_HEAD")
    if r.ok and r.out:
        f = Path(r.out) if Path(r.out).is_absolute() else tree / r.out
        try:
            heads = f.read_text().split()
        except OSError:
            heads = []
        if heads:
            return heads[0] if len(heads) == 1 else ""
    env = [k[len("GITHEAD_") :] for k in os.environ if k.startswith("GITHEAD_")]
    if env:
        return env[0] if len(env) == 1 else ""
    return os.environ.get(W.SQUASH_OF, "").strip()


def _squash_pending(tree: Path) -> bool:
    """A plain `git merge --squash` leaves SQUASH_MSG until the commit that concludes it:
    that commit lands a branch's work as one commit, which is a promotion by another name."""
    r = W.git(tree, "rev-parse", "--git-path", "SQUASH_MSG")
    if not (r.ok and r.out):
        return False
    return (Path(r.out) if Path(r.out).is_absolute() else tree / r.out).is_file()


def _merge_own_paths(tree: Path, paths: list[str]) -> list[str]:
    """The staged ``paths`` this commit is answerable for.

    A clean merge commit stages only what its parents already committed: none. A merge
    with conflicts resolved by hand stages every path the merged commit changed; those
    whose index entry IS the merged commit's came from there unchanged -- main's
    already-merged work, not this item's -- and are dropped (B07878037ab: 17 of them
    buried the one path that was the item's own). Outside a merge, or when git cannot
    say, ``paths`` unchanged: an unknown answer must not hide a path from the check.
    """
    if not paths or clean_merge_conclusion(tree):
        return []
    other = _merged_in(tree)
    if not other:
        return paths
    # `git_paths`, not `git`: a strict UTF-8 decode of `-z` output crashed on one
    # non-UTF-8 file name; it decodes as `staged_paths` does, so the names compare.
    differs = W.git_paths(tree, "diff", "--cached", "--no-renames", "--name-only", other)
    if differs is None:
        return paths
    return [p for p in paths if p in set(differs)]


def _commit_scope(tree: Path, paths: list[str], cfg: Config, *, lease: bool = False) -> list[str]:
    """The staged ``paths`` a check answers for: `_merge_own_paths` under
    `[enforce].merge_commit_scope = "own"`; every path under "all", save that the lease
    check still waves through git's own automatic merge (``lease``)."""
    if cfg.enforce.merge_commit_scope != "all":
        return _merge_own_paths(tree, paths)
    if lease and paths and clean_merge_conclusion(tree):
        return []
    return paths


def clean_merge_conclusion(tree: Path) -> bool:
    """Is the commit being made exactly the automatic merge of HEAD and one other commit?

    Then it adds nothing relative to its parents: every path it stages is already
    committed on one of them, and a lease check of the merge itself has nothing of its
    own to judge. (Whether the merged commits were made under a lease is their own
    commits' check -- or `--no-verify`'s, which this cannot see either.) Judging it
    against the committer's leases only ever went wrong: `ddflow merge` commits in the
    PRIMARY, whose derived identity holds nothing (B9b57176aac), from an event log the
    pre-commit framework may have stashed (Bc50bc7fb58), and the refusal left the
    primary mid-merge.

    Exact: the index must equal `git merge-tree --write-tree HEAD <it>`. A hand-resolved
    conflict, or anything added on top, differs and is checked as usual. A git too old
    for `merge-tree --write-tree` (< 2.38) answers False.
    """
    other = _merged_in(tree)
    if not other:
        return False
    auto = W.git(tree, "merge-tree", "--write-tree", "HEAD", other)
    if not auto.ok or not auto.out:
        return False  # conflicts (exit 1), or no --write-tree
    index = W.git(tree, "write-tree")
    return index.ok and index.out == auto.out.splitlines()[0]


def environment_branch_commit(repo: Path, cfg: Config) -> str:
    """Why this commit is refused as made directly on an environment branch, or "".

    GitLab flow's "upstream first": an environment branch ([flow].environments) only
    ever receives work by promotion, so a commit made on it is work the upstream branch
    never had, and the next promotion conflicts -- late. A merge or squash (what a
    promotion and `ddflow merge` commit) is not a direct commit and passes; so does a
    commit that stages nothing but ddflow's own files.
    """
    envs = list(getattr(getattr(cfg, "flow", None), "environments", None) or [])
    if not envs:
        return ""
    tree = _committing_tree(repo) or Path(repo)
    r = W.git(tree, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch = r.out.strip() if r.ok else ""
    if branch not in envs or _merged_in(tree) or _squash_pending(tree):
        return ""
    staged = staged_paths(repo)
    if staged is not None and all(any(p.startswith(x) for x in SELF_MANAGED) for p in staged):
        return ""
    chain = " -> ".join(env_chain(cfg, W.default_branch(Path(repo))))
    mode = cfg.enforce.environment_commits
    return "\n".join(
        [
            (
                f"ddflow: refusing a commit made directly on {branch!r}, an environment branch."
                if mode == "block"
                else f"ddflow: warning: a commit made directly on {branch!r}, an environment branch."
            ),
            "",
            f"An environment only receives work by promotion ({chain}), upstream first; a",
            "commit made here exists nowhere upstream and the next promotion conflicts.",
            "",
            "Fix by committing on a work branch and promoting it:",
            "    git switch -c <work-branch>      # keep this commit there",
            "    ddflow promote status            # what is ready to promote",
            "",
            f'Policy is [enforce].environment_commits = "{mode}" in .ddflow/config.toml;',
            (
                'set it to "warn" or "off" if committing here is deliberate (a hotfix on prod).'
                if mode == "block"
                else 'set it to "off" to silence this warning.'
            ),
        ]
    )


def check_commit(repo: Path, cfg: Config | None = None, *, agent: str = "") -> Verdict:
    """(exit_code, message). 0 allows the commit; 1 refuses it.

    Returns a *message*, not a print, so the same logic serves the hook, `doctor`, and
    a CI job without three copies of the wording.
    """
    cfg = cfg or Config.load(repo)
    env_mode = cfg.enforce.environment_commits
    env_msg = environment_branch_commit(repo, cfg) if env_mode != "off" else ""
    if env_msg and env_mode != "warn":
        return Verdict(FAIL, env_msg)
    code, msg = _check_lease(repo, cfg, agent=agent)
    if env_msg:
        msg = "\n\n".join(m for m in (env_msg + "\n\n(warning only)", msg) if m)
    if code == 0:  # a refusal says its own thing; the advisory rides on an allowed commit
        msg = "\n\n".join(m for m in (msg, _complexity_note(repo, cfg)) if m)
    if code == 0:
        from ..enforce_secrets import check_event_secrets  # imports this module: lazily

        scode, smsg = check_event_secrets(repo, cfg)
        code, msg = scode, "\n\n".join(m for m in (msg, smsg) if m)
    return Verdict(code, msg)


def _complexity_note(repo: Path, cfg: Config) -> str:
    """The commit-time warning for staged functions that rose towards the complexity guard."""
    warn_at = cfg.enforce.complexity_warn_at
    paths = staged_paths(repo) if warn_at > 0 else None
    if not paths:
        return ""
    tree = _index_tree(repo)

    def head(path: str) -> bytes | None:
        r = G.run(tree, "show", f"HEAD:{path}", binary=True, timeout=P.TIMEOUTS["git_listing"])
        return r.out_bytes if r.ok else None

    return CB.advice(CB.risen(paths, lambda p: staged_bytes(repo, p, tree=tree), head, warn_at))


def _split_leases(
    repo: Path, state, cfg: Config, me: str, here: Path, now: float, bound: bool = False
) -> tuple[list[str], dict[str, str], bool]:
    """(globs I hold, glob -> "item (holder)" of every other live lease, whether I hold any)."""
    mine: list[str] = []
    others: dict[str, str] = {}
    holds_any = False
    for item_id, lease in leases.unfinished_leases(state, cfg, now).items():  # as for `update`
        if _counts_as_mine(repo, lease, me, here, bound):
            holds_any = True
            mine.extend(lease.globs)
        else:
            for g in lease.globs:
                others[g] = f"{item_id} ({lease.holder})"
    return mine, others, holds_any


def _without_new_files(
    repo: Path, cfg: Config, uncovered: list[str], holds_any: bool, others: dict[str, str]
) -> list[str]:
    """``uncovered`` less the staged NEW files `[lease] new_file_globs` names: a fragment
    named after its own knob is nobody else's (B92e13a521f). An edit stays uncovered, and so
    does a path another agent's live lease names."""
    if not holds_any:
        return uncovered
    globs = new_file_globs(cfg)
    cand = [
        p
        for p in uncovered
        if any(path_in_glob(p, g) for g in globs) and not any(path_in_glob(p, o) for o in others)
    ]
    if not cand:
        return uncovered
    added = CH.changed_paths(_index_tree(repo), include=("staged",), renames=True, diff_filter="A")
    fresh = set(added or ())
    return [p for p in uncovered if p not in cand or p not in fresh]


def _without_branch_changed(
    repo: Path, uncovered: list[str], stolen: dict[str, str]
) -> tuple[list[str], dict[str, str]]:
    """Drop the held-by-another paths this merge-concluding commit's branch itself changed.

    A rival's lease taken after the branch committed a path must not strand the merge of
    main into it (B01ce0f1283): the branch's commits since the merge-base were judged when
    made, and the rival's lease cannot be widened around. Outside a merge, or when git
    cannot say, nothing is dropped."""
    if not stolen:
        return uncovered, stolen
    tree = _index_tree(repo)
    other = _merged_in(tree)
    if not other:
        return uncovered, stolen
    base = W.git(tree, "merge-base", "HEAD", other)
    if not (base.ok and base.out):
        return uncovered, stolen
    own = W.git_paths(tree, "diff", "--no-renames", "--name-only", base.out.split()[0], "HEAD")
    if own is None:
        return uncovered, stolen
    mine = set(own)
    drop = {p for p in stolen if p in mine}
    return [p for p in uncovered if p not in drop], {
        p: o for p, o in stolen.items() if p not in drop
    }


def _uncovered_paths(paths: list[str], mine: list[str], shared: list[str]) -> list[str]:
    """The staged paths neither shared nor inside a glob I hold."""
    return [
        p for p in paths if not is_shared(p, shared) and not any(path_in_glob(p, g) for g in mine)
    ]


def _lapsed_mine(
    repo: Path,
    state,
    uncovered: list[str],
    others: dict[str, str],
    me: str,
    here: Path,
    now: float,
    grace_s: float,
    bound: bool = False,
) -> list:
    """A lease that WOULD have been mine, by the same two tests, but has lapsed and was
    not taken over. Invisible above, so the message said "(no live lease)" and "claim
    the work" to the holder committing in its own tree, and the lapse was misread as
    an identity bug (B3e050cb66a, B5fde61b8a9). Still not a pass: named, not counted.

    Per path, not per lease (DX-lapsed-lease-merge-deadlock): a lease whose globs overlap
    another agent's live lease is withheld only because ACCEPTING it would wave a staged
    path that other lease covers -- the one acceptance that could take a held path. By
    that scope, the old overlap test withheld the lease for the paths too, stranding a
    lapsed item unable to commit its merge of main with no remedy that works (a heartbeat
    would revive the lease over someone's live paths, the race the STOP text warns
    against). Held per path still: a staged path the other live lease covers must take a
    live lease to commit, and `renew`'s revival refusal over a live claim
    (L-revival-judged-on-lease-globs) stays as is."""
    return [
        (item_id, lease)
        for item_id, lease in state.expired_leases(now, grace_s).items()
        if _counts_as_mine(repo, lease, me, here, bound)
        and any(path_in_glob(p, g) for p in uncovered for g in lease.globs)
        and not any(
            any(path_in_glob(p, o) for o in others)
            for p in uncovered
            if any(path_in_glob(p, g) for g in lease.globs)
        )
    ]


def _accepted_lapsed(cfg: Config, lapsed: list, me: str) -> list:
    """The lapsed leases `[enforce].lapsed_lease` lets this commit stand on: nobody took
    them over (`_lapsed_mine` already excludes any overlapping a live lease), so
    refusing the holder, or the agent in the item's own tree, for a lapse only costs a
    heartbeat it may not know to send (bug B8aa03801a0)."""
    policy = cfg.enforce.lapsed_lease
    if policy == "refuse":
        return []
    return [(i, lease) for i, lease in lapsed if policy == "accept" or lease.holder == me]


def _after_accepting(cfg: Config, uncovered: list[str], lapsed: list, me: str, now: float):
    """(paths still uncovered, lapsed leases still unaccepted, the note for accepted ones)."""
    accepted = _accepted_lapsed(cfg, lapsed, me)
    if not accepted:
        return uncovered, lapsed, ""
    left = [p for p in uncovered if not _covered_by(p, accepted)]
    return left, [x for x in lapsed if x not in accepted], _accepted_note(accepted, now, me)


def _covered_by(path: str, leases: list) -> bool:
    return any(path_in_glob(path, g) for _i, lease in leases for g in lease.globs)


def _accepted_note(accepted: list, now: float, me: str) -> str:
    lines = [
        "ddflow: allowed on a LAPSED lease nobody has taken over (policy [enforce].lapsed_lease).",
        "",
    ]
    for item_id, lease in accepted:
        lines += _lapsed_lines(item_id, lease, now, me, allowed=True)
    return "\n".join(lines).rstrip()


def _with_contested(
    repo: Path, log, cfg, state, paths, uncovered, me, here, now, bound=False
) -> tuple[list[str], dict[str, str]]:
    """``uncovered`` plus the paths a wildcard of mine covers that another live lease holds
    too (`enforce_contested`), and those paths with their holders."""
    twice = EC.contested(
        log,
        cfg,
        state,
        paths,
        lambda lz: _counts_as_mine(repo, lz, me, here, bound),
        lambda lz: here is not None and _made_tree(repo, lz) == here,
        now,
    )
    return uncovered + [p for p in twice if p not in uncovered], twice


def _check_lease(repo: Path, cfg: Config, *, agent: str = "") -> Verdict:
    """The lease half of `check_commit`."""
    policy = getattr(cfg, "enforce", None)
    mode = getattr(policy, "commit_without_lease", "warn") if policy else "warn"
    if mode == "off":
        return Verdict(OK, "")

    staged = staged_paths(repo)
    if staged is None:
        return (
            (0, _UNKNOWN_STAGED + "\n\n(warning only)") if mode == "warn" else (1, _UNKNOWN_STAGED)
        )
    stuck = set(_unstage_git_temp(repo, staged))
    paths = [p for p in staged if p in stuck or not _not_work(p)]
    paths = _commit_scope(_index_tree(repo), paths, cfg, lease=True)
    if not paths:
        return Verdict(OK, "")

    log = EventLog(repo, agent or cfg.agent.id or "", log_cfg=cfg.log)
    state = localize(fold(log.read_all(), strict=False), log, time.time())
    paths = _beyond_upgrade_output(repo, state, paths)
    if not paths:
        return Verdict(OK, "")
    now = time.time()
    me = log.agent_id
    here = _committing_tree(repo)
    bound = _tree_bound(repo, state, cfg, here, now)
    mine, others, holds_any = _split_leases(repo, state, cfg, me, here, now, bound)

    # A shared file (`[lease] shared_globs` / `append_only_globs`) is every live holder's
    # to edit (D-shared-globs): the changelog line each item adds is not a trespass.
    shared = shared_globs(cfg) if holds_any else []
    uncovered = _uncovered_paths(paths, mine, shared)
    uncovered = _without_new_files(repo, cfg, uncovered, holds_any, others)
    uncovered, twice = _with_contested(
        repo, log, cfg, state, paths, uncovered, me, here, now, bound
    )
    if not uncovered:
        return Verdict(OK, "")

    # A path another agent holds is the dangerous case and gets named separately: the
    # remedy is not "claim it", it is "stop".
    stolen = {p: owner for p in uncovered for g, owner in others.items() if path_in_glob(p, g)}
    stolen.update(twice)
    uncovered, stolen = _without_branch_changed(repo, uncovered, stolen)
    lapsed = _lapsed_mine(repo, state, uncovered, others, me, here, now, cfg.lease.grace_s, bound)
    uncovered, lapsed, note = _after_accepting(cfg, uncovered, lapsed, me, now)
    if not uncovered:
        return Verdict(OK, note)
    msg = _uncovered_message(cfg, state, uncovered, stolen, lapsed, mine, me, now, mode, agent)
    msg = f"{note}\n\n{msg}" if note else msg
    if mode == "warn":
        return Verdict(OK, msg + '\n\n(warning only; set the policy to "block" to refuse)')
    return Verdict(FAIL, msg)


def _beyond_upgrade_output(repo: Path, state, paths: list[str]) -> list[str]:
    """``paths`` less the ones whose staged bytes are exactly what an `upgrade --apply`
    recorded as written (`upgrade.applied` ``written``, or `pins regenerate`'s local record): the tool's own output needs no lease,
    but a file edited after the upgrade has another digest and does."""
    wrote: dict[str, set[str]] = {}
    for run in state.upgrade_runs.values():
        for rel, digest in (run.get("written") or {}).items():
            wrote.setdefault(rel, set()).add(digest)
    # A regenerated pin file is the same kind of output (bug B1579b8a1a9).
    for rel, digests in PW.load(repo).items():
        wrote.setdefault(rel, set()).update(digests)
    out = []
    for p in paths:
        data = staged_bytes(repo, p) if p in wrote else None
        if data is None or not ({UW.digest(data), _index_blob(repo, p)} & wrote[p]):
            out.append(p)
    return out
