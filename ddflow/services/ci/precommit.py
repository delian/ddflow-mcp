"""The repo's pre-commit config: what command the CI gate runs, and the tripwire hooks.

Split out of ``ddflow/services/ci.py``: the command resolution (``resolve_command``) and
the tripwire scan of the pre-push config (``tripwire_ids``).

It also runs that command (`_run_steps`): the several `pre-commit run` calls of a whole-suite run are
a step each. As one shell line they shared one test report, which each pytest overwrote, and one
time (B-full-run-loses-its-test-times). The caller starts the process of a step.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

from ...config import Config
from ..cmdrunner import CommandRun
from ..testrunner.pytest_runner import runs_pytest

PRE_COMMIT_CONFIG = ".pre-commit-config.yaml"
#: The pre-push run every derived default command is recognised by; the all-files arg is the
#: only part `scope_to_diff` replaces (the configured run now checks the change, Bf333cb2f5d).
PRE_PUSH_RUN = "pre-commit run --hook-stage pre-push"
DEFAULT_COMMAND = f"{PRE_PUSH_RUN} --all-files"


def resolve_command(repo: Path, cfg: Config) -> tuple[str, str]:
    """(command, why-not): the configured command, else the project's pre-push stage, else
    nothing to run (and the reason, so the gate says "unavailable" rather than passing)."""
    if cfg.ci.command.strip():
        return cfg.ci.command.strip(), ""
    if not (Path(repo) / PRE_COMMIT_CONFIG).is_file():
        return "", f"no [ci].command and no {PRE_COMMIT_CONFIG}: there is nothing to run"
    return DEFAULT_COMMAND, ""


_REPO_START = re.compile(r"^\s*-\s+repo:")
_HOOKS_KEY = re.compile(r"^(?P<ind>\s*)hooks:\s*(#.*)?$")
_HOOK_ID = re.compile(r"^\s*(?:-\s+)?id:\s*[\"']?(?P<id>[^\s\"'#]+)")
_HOOK_NAME = re.compile(r"^\s*(?:-\s+)?name:\s*(?P<q>[\"']?)(?P<name>.+?)(?P=q)\s*(?:(?<=\s)#.*)?$")
_HOOK_ENTRY = re.compile(r"^(?P<ind>\s*(?:-\s+)?)entry:\s*(?P<entry>.*)$")
_FAIL_LANGUAGE = re.compile(r"^\s*(?:-\s+)?language:\s*[\"']?fail[\"']?\s*(#.*)?$")
_LIST_ITEM = re.compile(r"^\s*-\s*[\"']?(?P<v>[\w-]+)[\"']?\s*(#.*)?$")
#: The names pre-commit gives the pre-push stage (the old and the new).
_PUSH_STAGES = ("pre-push", "push")


def _runs_at_pre_push(stages: list[str] | None) -> bool:
    return stages is None or any(s in _PUSH_STAGES for s in stages)


def _hook_blocks(lines: list[str]) -> list[list[str]]:
    """The lines of each hook of the config: every list item under a ``hooks:`` key, whatever
    key it starts with (YAML mappings are unordered) -- a line of its own ends the block when it
    is as shallow as the item before it."""
    blocks: list[list[str]] = []
    hooks_indent: int | None = None
    item_indent: int | None = None
    for line in lines:
        text = line.lstrip()
        indent = len(line) - len(text)
        if m := _HOOKS_KEY.match(line):
            hooks_indent, item_indent = len(m["ind"]), None
        elif _REPO_START.match(line):
            hooks_indent = item_indent = None
        elif hooks_indent is not None and text and not text.startswith("#"):
            if indent <= hooks_indent and not text.startswith("-"):
                hooks_indent = item_indent = None  # a key of the enclosing mapping again
            elif text.startswith("-") and (item_indent in (None, indent)):
                item_indent = indent
                blocks.append([line])
            elif blocks:
                blocks[-1].append(line)
    return blocks


def _pre_push_hooks(tree: Path) -> list[tuple[str, list[str]]]:
    """``(id, its lines)`` of every hook of the project's pre-commit config that runs at the
    pre-push stage, in the config's order ([] without a readable config)."""
    try:
        lines = (Path(tree) / PRE_COMMIT_CONFIG).read_text("utf-8").splitlines()
    except OSError:
        return []
    default_stages = _stage_list(lines, "default_stages", top=True)
    found: dict[str, list[str]] = {}
    for body in _hook_blocks(lines):
        ident = next((m["id"] for ln in body if (m := _HOOK_ID.match(ln))), "")
        stages = _stage_list(body, "stages", top=False) or default_stages
        if ident and _runs_at_pre_push(stages):
            found.setdefault(ident, []).extend(body)
    return list(found.items())


def pre_push_hook_ids(tree: Path) -> list[str]:
    """The ids of the hooks the pre-push run of ``tree`` takes."""
    return [ident for ident, _body in _pre_push_hooks(tree)]


def tripwire_ids(tree: Path) -> list[str]:
    """The hooks of the project's pre-commit config that are tripwires (`language: fail`) and
    run at the pre-push stage: they fire when a changed path matches their `files:`, which is a
    statement about a DIFF, and over every tracked file they fail whenever the paths they guard
    exist at all. A tripwire kept to another stage (`stages: [pre-commit]`) is not one the
    pre-push run has, so it is not named."""
    return [
        ident
        for ident, body in _pre_push_hooks(tree)
        if any(_FAIL_LANGUAGE.match(ln) for ln in body)
    ]


def _stage_list(lines: list[str], key: str, *, top: bool) -> list[str] | None:
    """The stages a ``key:`` line (inline list or block list) names; None when it is absent."""
    for i, line in enumerate(lines):
        indent = "" if top else r"\s*(?:-\s+)?"
        m = re.match(rf"^{indent}{key}:\s*(?P<inline>\[[^\]]*\])?", line)
        if not m:
            continue
        if m["inline"]:
            return [x.strip(" \"'") for x in m["inline"].strip("[]").split(",") if x.strip()]
        out = []
        for nxt in lines[i + 1 :]:
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                continue  # a comment or a blank line inside the list is not its end
            item = _LIST_ITEM.match(nxt)
            if not item:
                break
            out.append(item["v"])
        return out
    return None


def _manual_hook_ids(tree: Path) -> list[str]:
    """Ids explicitly assigned to the slow manual stage, never stage-agnostic hooks.

    Selecting ids is essential: pre-commit otherwise runs every stage-agnostic hook again,
    and a default_stages list containing manual would re-run the whole ordinary tier too.
    """
    try:
        lines = (Path(tree) / PRE_COMMIT_CONFIG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    default = _stage_list(lines, "default_stages", top=True) or []
    found: list[str] = []
    for body in _hook_blocks(lines):
        own = _stage_list(body, "stages", top=False)
        stages = default if own is None else own
        ident = next((m["id"] for ln in body if (m := _HOOK_ID.match(ln))), "")
        if ident and "manual" in stages and not any(s in _PUSH_STAGES for s in stages):
            found.append(ident)
    return found


def with_slow_tier(repo: Path, cfg: Config, command: str) -> str:
    """Append only the explicitly manual hook ids to a default whole-suite command once.

    A custom CI command is the operator's complete decision, and a selected/fast run stays
    cheap: only the caller that resolved a default full command applies this composition.
    """
    slow = _manual_hook_ids(repo) if command else []
    if (
        not command
        or "--hook-stage manual" in command
        or PRE_PUSH_RUN not in command
        or cfg.ci.command.strip()
        or not slow
    ):
        return command
    runs = " && ".join(f"pre-commit run {hook} --hook-stage manual --all-files" for hook in slow)
    return f"{command} && {runs}"


#: The step that runs the pre-push stage, and the only one of a command that is not taken apart.
FIRST = "hooks"
#: The calls ddflow itself writes (`DEFAULT_COMMAND`, `with_slow_tier`, `shell.scope_to_diff`,
#: `runner_stages.localize_hooks`). One of the same form that somebody else wrote runs the same way:
#: once, with the output it would have; a command of any other form is run as written.
_OWN = re.compile(
    r"pre-commit run (?:-c (?P<config>[\w./@%+=:,-]+|'[^']*'(?:\"'\"'[^']*')*) )?"
    r"(?:--hook-stage pre-push (?:--all-files|--from-ref \w+ --to-ref HEAD)"
    r"|(?P<hook>[\w.][\w.-]*) --hook-stage manual --all-files)"
)
_CHECK = re.compile(r"^\S.*\.{3,}.*(?:Passed|Failed|Skipped)\s*$")
_ID = re.compile(r"^- hook id: (\S+)\s*$")
#: A hook of the config that always prints its output.
_LOUD = re.compile(r"^\s*(?:-\s+)?verbose:\s*true\b", re.I)
_SECONDS = re.compile(r"^- duration: ([\d.]+)s\s*$")


@dataclass(frozen=True)
class _Step:
    name: str
    command: str
    config: str = PRE_COMMIT_CONFIG


def _own(call: str) -> re.Match[str] | None:
    """``call`` read by `_OWN`, if its config path is also quoted as ddflow quotes it."""
    m = _OWN.fullmatch(call)
    path = (m and m["config"]) or ""
    return m if not path or shlex.quote("".join(shlex.split(path))) == path else None


def _steps(command: str) -> list[_Step]:
    """The calls of a ``command`` ddflow wrote, each with its name; [] for any other command."""
    calls = command.split(" && ")
    own = [_own(call) for call in calls]
    if not all(own):
        return []
    return [
        _Step(m["hook"] or FIRST, call, "".join(shlex.split(m["config"] or PRE_COMMIT_CONFIG)))
        for m, call in zip(own, calls, strict=True)
        if m
    ]


def _blocks(output: str) -> Iterator[list[str]]:
    """``output`` cut before each check's line. With ``--verbose`` the line after it is the check's
    id: another line that merely looks like one is what a check printed."""
    lines = output.splitlines(keepends=True)
    block: list[str] = []
    for at, line in enumerate(lines):
        if _CHECK.match(line) and at + 1 < len(lines) and _ID.match(lines[at + 1]):
            yield block
            block = []
        block.append(line)
    yield block


def _runs_pytest(tree: Path, names: list[str]) -> bool:
    """Whether a hook the report calls by one of ``names`` (its name, else its id) runs pytest. One
    whose command its own repository holds is not known to."""
    try:
        lines = (Path(tree) / PRE_COMMIT_CONFIG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for body in _hook_blocks(lines):
        name = next((m["name"] for ln in body if (m := _HOOK_NAME.match(ln))), "")
        called = name or next((m["id"] for ln in body if (m := _HOOK_ID.match(ln))), "")
        if called in names and runs_pytest(_entry(body)):
            return True
    return False


def _entry(body: list[str]) -> str:
    """The command of a hook: its `entry:` line and what is folded below it."""
    words: list[str] = []
    key = -1  # how far in the key stands, once it was seen
    for line in body:
        if key < 0:
            if m := _HOOK_ENTRY.match(line):
                key = len(m["ind"])
                words = [m["entry"].strip("\"'>|- ")]
        elif len(line) - len(line.lstrip()) > key:
            words.append(line.strip())
        else:
            break
    return " ".join(words)


def _loud_hook_ids(config: Path) -> frozenset[str]:
    """The hooks whose ``config`` says `verbose: true`: pre-commit always prints what they say."""
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except OSError:
        return frozenset()
    loud = [body for body in _hook_blocks(lines) if any(_LOUD.match(ln) for ln in body)]
    return frozenset(m["id"] for body in loud for ln in body if (m := _HOOK_ID.match(ln)))


def _read_verbose(output: str, loud: frozenset[str] = frozenset()) -> tuple[str, dict[str, float]]:
    """The output of `pre-commit run --verbose` as it is without the option, and the seconds of each
    check by its id. Without it a check that passed prints its line only, and one that failed no
    duration; a ``loud`` one always prints all."""
    told, seconds = [], {}
    for block in _blocks(output):
        ident = _ID.match(block[1]) if len(block) > 1 else None
        if ident is None:  # what stood before the first check
            told += block
            continue
        quiet = [line for line in block if not _SECONDS.match(line)]
        if len(quiet) < len(block):
            took = next(m for line in block if (m := _SECONDS.match(line)))
            seconds[ident[1]] = seconds.get(ident[1], 0.0) + float(took[1])
        if ident[1] in loud:
            told += block
        else:
            told += quiet if block[0].rstrip().endswith("Failed") else block[:1]
    return "".join(told), seconds


def _run_steps(
    command: str,
    budget_s: int,
    one: Callable[[_Step, int], CommandRun],
    tree: Path = Path(),
) -> tuple[CommandRun, dict[str, float]]:
    """``command`` step by step within ``budget_s`` seconds, each run in ``tree`` by ``one``: the last
    that ran, with the output and the seconds of all, and what each check took."""
    todo, before, spent = _steps(command), "", 0.0
    seconds: dict[str, float] = {}
    if not todo:  # not ddflow's own: run and told as it is
        return one(_Step(FIRST, command), budget_s), seconds
    for step in todo:
        verbose = replace(step, command=f"{step.command} --verbose")
        loud = _loud_hook_ids(tree / step.config)  # before a check can rewrite it
        got = one(verbose, max(1, int(budget_s - spent)))
        told, took = _read_verbose(got.out, loud)
        for check, s in took.items():
            seconds[check] = seconds.get(check, 0.0) + s
        spent += got.elapsed_s
        got = replace(got, command=command, out=before + told, elapsed_s=spent)
        before = got.output
        if not got.ran or got.code:
            break
    return got, seconds
