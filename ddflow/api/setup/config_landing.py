"""An approved settings change goes onto main at once, as a commit of its own (B7b797e6873).

The operator decided it (Qffb91c0e9c, 2027-01-01): one approval, one landed change, without an item,
a review or a test run. So the request says it, in words and in what the approval is bound to: an
approval that did not say it is none for it. Only the operator's own answer counts, for one key, one
value and one checkout, once, for the agent that asked (`config._approval_stamp`). Both files must
be as main has them, and whatever fails puts them back and leaves the approval unused.

Ports and adapters: application layer over `services.configcommit`; it opens no file and no
process."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters.toml import DEFAULT as TOML
from ...config import Config
from ...core import outcome as O
from ...infra import worktree as W
from ...services import configcommit as CC
from ...services.approvals import config_record as CR

#: What a request or a commit message shows of a value.
_SHOWN = 160


def _cut(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _SHOWN else f"{flat[: _SHOWN - 3]}..."


@dataclass(frozen=True)
class Plan:
    """What the operator is asked for, and what the landing then must be."""

    key: str
    literal: str  #: the new value as the file will spell it
    old: str  #: what the file says now
    branch: str
    attributes: tuple[str, ...] = ()  #: the lines `.gitattributes` gets with it
    result: str = ""  #: the settings file with the change

    def args(self) -> dict[str, str]:
        """What the approval is bound to, beside the key, the value and the layer."""
        said = {"committed_to": self.branch}
        if self.attributes:
            said["gitattributes"] = "; ".join(self.attributes)
        return said

    def evidence(self) -> list[str]:
        """What the request says of it."""
        return [
            f"  effect  : committed to {self.branch} at once, as a commit of its own: "
            + "no item, no review, no test run",
            f"  now     : {_cut(self.old)} -> {_cut(self.literal)}",
            *(f"  also in that commit: .gitattributes gets `{line}`" for line in self.attributes),
        ]

    def message(self, approval: str) -> str:
        return f"config: {self.key} = {_cut(self.literal)} (operator approval {approval})"


def _said(settings: str, key: str) -> str:
    """What the settings file says of ``key``."""
    at: Any = TOML.loads(settings)
    for part in key.split("."):
        if not isinstance(at, dict) or part not in at:
            return "not set (the default holds)"
        at = at[part]
    return str(at)


def plan(repo: Path, key: str, literal: str, result: str) -> Plan | str:
    """The change as it would land, ``result`` being the settings file with it; or why it cannot
    be: asked before the operator is, and again before the approval is used."""
    if why := CC.problem(repo):
        return why
    now = (Path(repo) / CC.SETTINGS).read_text(encoding="utf-8")
    if now == result:
        return f"{key} is {_cut(literal)} already: there is nothing to approve"
    return Plan(
        key=key,
        literal=literal,
        old=_said(now, key),
        branch=W.default_branch(repo),
        attributes=tuple(CC.attribute_lines(repo, result)),
        result=result,
    )


def not_the_operators(row: dict[str, Any] | None) -> str:
    """Why the approval ``row`` is not the operator's own answer, or "". A standing rule approves
    nothing that lands unreviewed."""
    if row and (row.get("policy") or row.get("via") == "policy"):
        return (
            f"{row['id']} was answered by a standing rule, and a setting goes onto main only on the "
            "operator's own answer: ask with `--approval request`"
        )
    return ""


@dataclass
class Spent:
    """What using the approval gave: ``refused``, or the stamp and the use to give back."""

    refused: O.Outcome | None = None
    stamp: dict[str, Any] | None = None
    use: str = ""


def _undo(repo: Path, was: dict[str, bytes | None]) -> str:
    """Put both files back, and the record of where the settings came from with them."""
    wrote = CC.before(repo)
    left = CC.put_back(repo, was, wrote)
    old, new = was[CC.SETTINGS], wrote[CC.SETTINGS]
    back = CC.before(repo)[CC.SETTINGS] == old  # whatever became of the other file
    if back and old is not None and new is not None and old != new:
        path = Path(repo) / CC.SETTINGS
        then, now, _own = CR.states(repo, path, new.decode("utf-8"), old.decode("utf-8"))
        CR.wrote(repo, then, now, ())
    return left


def _by_another_hand(asked: Plan) -> O.Outcome:
    """Somebody saved the file between the look and the write, so it holds their change beside the
    approved one. Neither is thrown away, and neither goes onto main."""
    return O.failed(
        "config",
        f"{asked.key} is set, and not committed: {CC.SETTINGS} was changed by another hand in the "
        "same moment and now holds that change too. Look at it with `git diff`, and commit both or "
        "take one back",
        key=asked.key,
        rows=[],
        text="",
    )


def land(
    repo: Path,
    cfg: Config,
    asked: Plan,
    approval: str,
    *,
    again: Callable[[], Plan | str],
    spend: Callable[[], Spent],
    write: Callable[[dict[str, Any]], O.Outcome],
    give_back: Callable[[str, str], Any],
) -> O.Outcome:
    """Use ``approval``, write the setting and commit it, while no other lane merges or commits
    here. ``again`` works the plan out anew, ``spend`` uses the approval, ``write`` writes the
    setting, ``give_back`` (the use, why) returns one that led to nothing."""

    def no(why: str, left: str = "") -> O.Outcome:
        state = f"The change is not on main, but still in the files: {left}" if left else ""
        return O.refused(
            "config",
            f"refusing: {why}. {state or 'Nothing was written'}, and {approval} is unused",
            key=asked.key,
            rows=[],
            text="",
        )

    with CC.turn(repo, cfg.worktree.merge_wait_s) as busy:
        if busy:
            return no(busy)
        fresh = again()
        if isinstance(fresh, str):
            return no(fresh)
        if fresh.args() != asked.args():
            return no("what goes into the commit changed since it was worked out: ask again")
        since, was = W.rev(repo, "HEAD"), CC.before(repo)
        spent = spend()
        if spent.refused is not None:
            return spent.refused
        made = why = note = ""
        try:
            done = write(spent.stamp or {})
            if done:
                added = tuple(done.data.get("gitattributes_added") or ())
                if CC.before(repo)[CC.SETTINGS] != fresh.result.encode("utf-8"):
                    return _by_another_hand(asked)
                if sorted(added) != sorted(asked.attributes):
                    why = ".gitattributes would get other lines than the request showed"
                else:
                    made, why, note = CC.commit(repo, asked.message(approval), since, was)
        except BaseException:
            _undo(repo, was)
            give_back(spent.use, "the change could not be written or committed")
            raise
        if done and made:
            done.data["committed"] = made
            done.data["commit_note"] = (
                f"\n  committed to {asked.branch} as {made[:12]}, this change alone"
                + (f"\n  {note}" if note else "")
            )
            done.data["text"] = f"{done.data.get('text', '')}{done.data['commit_note']}"
            return done
        left = _undo(repo, was)
        give_back(spent.use, why or "the setting was not written")
        if not done:
            return done
        return no(why, left)
