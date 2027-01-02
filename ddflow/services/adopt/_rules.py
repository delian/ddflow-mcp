"""The managed rules block and what `rules_status` judges.

`AGENTS.md` is the one instructions file more than thirty agents read; this is where its
block is generated, stamped and compared, and where a project's rules surfaces are checked
against it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ...infra.fsio import Managed, RegionError
from ._aider import AIDER_READS
from ._targets import AGENT_TARGETS

#: The managed rules block in `AGENTS.md`, `CLAUDE.md` and the block-form native rules: the
#: D-doc-regions grammar with the writer's version, format level and body digest
#: (`fsio.Managed`), so an older, newer or hand-edited block is told apart, not just "differs".
BLOCK = Managed("rules/work-queue")

#: The markers ddflow wrote before the stamped grammar. Still READ -- a project adopted by an
#: older ddflow carries them -- and migrated to `BLOCK` the next time the block is written.
LEGACY_BEGIN = "<!-- DDFLOW:BEGIN (managed — edits inside this block are overwritten) -->"
LEGACY_END = "<!-- DDFLOW:END -->"

# The per-project text, deliberately SHORT.
#
# When ddflow is reached over MCP, the tool descriptions already carry the how: what
# each call does, what its arguments mean, what an exit code means. Repeating that here
# would be a second copy that drifts from the first, and the first is the one the model
# actually reads at call time. So this block carries only what a tool description
# cannot: that this project HAS a queue, that you must claim before you edit, and the
# four rules that are enforced rather than requested (defined once in the driver).
#
# Projects that drive ddflow from a shell instead get the same block plus a pointer to
# the full driver, which is where the long form lives.
_SECTION = """## Work queue — ddflow

Work is a queue of **phases** and **tasks** with dependencies and write globs. The
event log in `.ddflow/events/` is the committed source of truth; all else is derived.

**Start with `ddflow_brief`** (MCP) or `ddflow brief` (shell): recovery, ready and
blocked work, and ranked lessons replace the lesson and rule files.

**Claim before you edit.** `ddflow_claim` leases the item in an isolated
worktree. A parallel agent can destroy an unclaimed edit.

**Reconcile drift before work.** Preserve worktrees. Respect live leases.
Sync the item's recorded base and follow the driver's checks.

**Pre-file triage.** For any task or bug, check for duplicates or a closable overlap,
check what is planned, and reuse core modules and prior research. Ask the operator only
for person-decisions. File in the right phase (create one if needed), with `--needs`
and `no-deps` for no prerequisite. For bugs, set phase and `--needs` on the fix task.

**Fix the cause, don't avoid it.** No skip, retry, longer timeout or smaller run
instead of a fix. A workaround needs its cause filed first.

**Delegate implementation by default.** Controllers select or file triaged work
and follow the approved nonblocking `ddflow-delegate` plan. Greetings, status and read-only
turns create no item or lease. Managed workers implement their item and never delegate again.

Then: `ddflow_next` → `ddflow_claim` → work in the worktree → `ddflow_gate_status`
and satisfy each gate → `ddflow_merge` → `ddflow_complete`. Before ending: `ddflow stop`.

**Four rules are enforced** (defined once, with recorded exceptions, in the
driver: `{driver_path}#the-four-enforced-rules`): a gate that could not run is `unavailable`, never
`passed`; every gate has a recorded outcome; reviewer independence (a different family
preferred, a different model accepted as tier `model`, never the author's own); a bug
closes with a regression test, and the record says how it was proven. Terms: `{driver_path}#glossary`.

**After a restart:** if the brief shows `RESUME LANES`, ask once, resume under the SAME
identity, heartbeat first; never touch `PEER_LIVE`.

**Record as you go:** operator words verbatim (`ddflow session prompt`), decisions,
bugs before fixes, and lessons after surprises.

**Before anything non-trivial:** `ddflow recall "<what you are about to do>"`.

**Companions:** `ddflow companions` lists gate tools; install only with agreement,
else record the gate `unavailable`.

**Exit codes:** `0` fine · `1` failure · `2` could not run / nothing to do · `3`
refused. Never treat `2` as `0`.

{driver_line}
"""

_DRIVER_LINE = "Full driver: [`{driver}`]({driver}) · per-agent notes: `{deltas}/`"


def project_body(docs_dir: str = "docs/ddflow") -> str:
    """The text of the managed block this version of ddflow would write, without its markers.

    Factored out of `adopt` so `rules_status` can compare what is ON DISK against what
    SHOULD be there. Two generators would be two answers to the same question, and the
    drift between them would be invisible in exactly the file that tells an agent how to
    behave.
    """
    return _SECTION.format(
        driver_path=f"{docs_dir}/drivers/implement-phase.md",
        driver_line=_DRIVER_LINE.format(
            driver=f"{docs_dir}/drivers/implement-phase.md",
            deltas=f"{docs_dir}/drivers/deltas",
        ),
    )


def project_section(docs_dir: str = "docs/ddflow") -> str:
    """The managed block as written to a file: `project_body` between its stamped markers."""
    return BLOCK.render(project_body(docs_dir))


def block_body(text: str) -> str | None:
    """The managed block's body in ``text`` -- under the stamped markers or the legacy ones --
    or None when the file holds no block. Raises RegionError for broken markers."""
    at = BLOCK._region().find(text)
    if at is not None:
        return text[at[1] : at[2]]
    if has_legacy_block(text):
        return text[text.index(LEGACY_BEGIN) + len(LEGACY_BEGIN) : text.index(LEGACY_END)]
    if LEGACY_BEGIN in text and LEGACY_END in text:
        raise RegionError("the legacy block markers are reversed")
    return None


def has_legacy_block(text: str) -> bool:
    """Is there a block under the legacy markers (begin before end, no stamped block too)?"""
    return (
        LEGACY_BEGIN in text
        and LEGACY_END in text
        and text.index(LEGACY_BEGIN) + len(LEGACY_BEGIN) <= text.index(LEGACY_END)
        and not BLOCK.owns(text)
    )


def block_marker(line: str) -> str:
    """`"begin"` or `"end"` when this line is the managed block's marker (either grammar),
    else ""."""
    if LEGACY_BEGIN in line or f"ddflow:begin {BLOCK.name}" in line:
        return "begin"
    if LEGACY_END in line or f"ddflow:end {BLOCK.name}" in line:
        return "end"
    return ""


def block_spans(text: str) -> list[tuple[int, int]]:
    """Where each managed block sits in ``text``, in file order: `(start, stop)` offsets from
    the begin line through the end line (newline included), whichever marker grammar it is
    written in. A marker is a whole line starting in column 0, so one quoted in prose or
    shown indented as an example is not one. Raises
    RegionError for markers that do not pair up (a begin inside a block, an end outside)."""
    region = BLOCK._region()
    begin, end = re.compile(region.begin or ""), re.compile(region.end or "")
    spans: list[tuple[int, int]] = []
    open_at: int | None = None
    at = 0
    for line in text.splitlines(keepends=True):
        bare = line.rstrip("\n").removesuffix("\r")
        if begin.fullmatch(bare) or bare == LEGACY_BEGIN:
            if open_at is not None:
                raise RegionError("a managed block begins inside another")
            open_at = at
        elif end.fullmatch(bare) or bare == LEGACY_END:
            if open_at is None:
                raise RegionError("a managed block ends without a beginning")
            spans.append((open_at, at + len(line)))
            open_at = None
        at += len(line)
    if open_at is not None:
        raise RegionError("a managed block begins and never ends")
    return spans


def block_count(text: str) -> int:
    """How many managed blocks ``text`` holds (both marker grammars); 0 for a file whose
    markers do not pair up (`_block_state` reports that as a removed section)."""
    try:
        return len(block_spans(text))
    except RegionError:
        return 0


#: The rules surfaces whose state `rules_status` reports. `AGENTS.md` is the one more than
#: thirty agents read; `CLAUDE.md` only counts once it exists, because writing it into a
#: project that does not use Claude Code would be noise.
AGENTS_MD, CLAUDE_MD = "AGENTS.md", "CLAUDE.md"
RULES_FILES = (AGENTS_MD, CLAUDE_MD)

MISSING, NO_BLOCK, STALE, CURRENT = "missing", "no_block", "stale", "current"
#: More than one managed block in one file (an older ddflow appended its own beside a newer
#: one's): which to trust is ambiguous, so it is a problem, not drift. A refresh collapses them.
DUPLICATE = "duplicate"
#: A native rule that EXISTS and does not bind. `alwaysApply: false` makes Cursor load the
#: file only when it feels like it, which for claim-before-you-edit is the same as not
#: having it — and strictly worse than stale TEXT, because the text is fine and inert.
#: Reported at the severity of missing, not of drifted.
NOT_BINDING = "not_binding"


@dataclass
class RulesState:
    """One rules file, and whether it still says what this ddflow would say."""

    path: str
    state: str
    #: The stamped block's body no longer matches the digest it was written with: a person
    #: changed it (so a refresh keeps their version in `.local-edits`).
    edited: bool = False
    #: The block carries the stamped markers (so "differs" is proven to be an unedited older
    #: copy unless `edited`); False for the legacy markers, which hold no digest.
    stamped: bool = False
    #: The stamped block was written at a higher format level than this ddflow understands.
    newer: bool = False
    #: How many managed blocks the file holds (`block_count`); more than one is `DUPLICATE`.
    blocks: int = 0

    @property
    def needs_attention(self) -> bool:
        return self.state != CURRENT

    def render(self) -> str:
        # `not_binding` means "present and will not take effect", and the REASON differs by
        # surface. It used to render Cursor's reason for every one of them, so an operator
        # whose `.aider.conf.yml` was missing its `read:` entry was told that `alwaysApply`
        # was not true — about a file that has no such key. A message that names the wrong
        # cause is worse than a generic one: it sends the reader to fix something that is
        # not broken.
        if self.state == NOT_BINDING:
            return f"{self.path} exists but does not bind: {self.not_binding_reason}"
        return {
            MISSING: f"{self.path} does not exist — the agent has no project rules at all",
            NO_BLOCK: f"{self.path} exists but its ddflow section was removed",
            STALE: self._stale_line(),
            DUPLICATE: (
                f"{self.path} holds {self.blocks} managed blocks, where one is meant "
                "(an older ddflow's adopt appended its own beside the newer one's)"
            ),
            CURRENT: f"{self.path} is current",
        }[self.state]

    def _stale_line(self) -> str:
        """Say WHICH difference this is, from what the stamp proves (D-compat 2): a section a
        newer ddflow wrote is not 'older', a hand edit is not 'from an older version', and a
        copy with no stamp cannot be told either way."""
        if self.newer:
            return (
                f"{self.path}'s ddflow section was written at a newer format level than "
                "this ddflow understands; upgrade ddflow (a refresh will not overwrite it)"
            )
        if self.edited:
            return (
                f"{self.path}'s ddflow section was edited by hand since ddflow wrote it "
                "(a refresh keeps your version in a .local-edits file)"
            )
        if self.stamped:
            return f"{self.path}'s ddflow section is from an older version and has drifted"
        return (
            f"{self.path}'s ddflow section differs from what this ddflow writes "
            "(it carries no version stamp, so nothing says whether it is an older copy "
            "or was edited)"
        )

    @property
    def not_binding_reason(self) -> str:
        """Why this surface will not take effect, in its OWN terms."""
        if self.path.endswith(".aider.conf.yml"):
            return (
                f"it does not list `{AIDER_READS}` under `read:`, and Aider loads no "
                f"instruction file it was not told to load"
            )
        return "`alwaysApply` is not true, so the agent may never load it"


#: Frontmatter that makes a Cursor project rule BIND. `alwaysApply: true`, because
#: claim-before-you-edit is not a rule that should depend on the model choosing to load it.
_NATIVE_FRONTMATTER = (
    "---\n"
    "description: >-\n"
    "  How work is queued, claimed and reviewed in this project. Read before\n"
    "  starting any task, and before editing any file.\n"
    "globs:\n"
    "alwaysApply: true\n"
    "---\n\n"
)


def native_rule_text(docs_dir: str = "docs/ddflow") -> str:
    """The exact content of an agent's NATIVE rules file.

    The same managed block as `AGENTS.md`, with the markers stripped and binding
    frontmatter added — so the two copies cannot say different things. Factored out for the
    same reason `project_section` was: the checker has to compare against what the writer
    writes, and two generators would be two answers.
    """
    return _NATIVE_FRONTMATTER + project_body(docs_dir).strip() + "\n"


def adopted_agents(repo: Path, *, docs_dir: str = "docs/ddflow") -> list[str]:
    """Which agents this project was adopted FOR, read from the driver deltas on disk.

    Nothing records the list — `adopt` takes it as an argument and writes per-agent files.
    The deltas are therefore the only durable trace, and they are what tells the checker
    whether `.cursor/rules/ddflow.mdc` is expected here or would be noise.
    """
    deltas = Path(repo) / docs_dir / "drivers" / "deltas"
    if not deltas.is_dir():
        return []
    present = {p.name for p in deltas.glob("*.md")}
    return sorted(key for key, t in AGENT_TARGETS.items() if t.delta in present)


def has_been_adopted(repo: Path, *, docs_dir: str = "docs/ddflow") -> bool:
    """Has `adopt` ever run here — as distinct from `init`?

    The distinction matters and `.ddflow/config.toml` cannot make it: `init` writes that file
    too. So a project that only ran `init` has no `AGENTS.md`, CORRECTLY, and reporting its
    absence would be reporting a rules file that was never asked for — on every tool call.
    The drivers are the marker, because writing them is the first thing `adopt` does.
    """
    return (Path(repo) / docs_dir / "drivers" / "implement-phase.md").is_file()


def _stamped(text: str) -> bool:
    try:
        return BLOCK.stamp(text) is not None
    except RegionError:
        return False


def block_newer(text: str) -> bool:
    """Was the stamped managed block in ``text`` written at a newer format level?"""
    try:
        return BLOCK.state(text) == "newer"
    except RegionError:
        return False


def block_version(path: Path) -> str | None:
    """The version stamped on the managed block in the file at ``path``; None when the file
    is unreadable, holds no stamped block, or holds several stamped ones (which one wrote it
    is moot); a legacy block beside the one stamped block does not matter."""
    try:
        text = Path(path).read_text("utf-8", errors="replace")
        return BLOCK.version(text)
    except (OSError, RegionError):
        return None


def block_edited(text: str) -> bool:
    """Was the stamped managed block in ``text`` changed by hand since it was written?"""
    try:
        return BLOCK.state(text) == "edited"
    except RegionError:
        return False


def _block_state(text: str, want: str) -> str:
    """CURRENT when the file's managed block says what this ddflow would write, NO_BLOCK when
    it holds none (or its markers are broken), else STALE. A block under the legacy markers
    is STALE even when its words match: the next write migrates it to the stamped grammar.
    More than one block, in either grammar, is DUPLICATE."""
    if block_count(text) > 1:
        return DUPLICATE
    try:
        body = block_body(text)
    except RegionError:
        return NO_BLOCK
    if body is None:
        return NO_BLOCK
    if has_legacy_block(text) or body.strip() != want:
        return STALE
    return CURRENT
