"""The route text of an operator-only refusal (RA-prompt), in one place.

Every refusal that tells an agent an act is the operator's names the same route: file the
ask, show the operator the question, re-run with ``--approval ID``. The wording is the
``approvals`` prompt template (``ddflow prompts show approvals``), so a project can edit it;
the ids and command names that go into it are validated here and are never free text.

This module only words a refusal. It grants nothing and checks nothing: whether an act may
proceed stays in ``consume.py`` and the ask engine.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from ...config import Config
from ...config_sections.agent import ASK_WAIT_MAX_S
from ...infra import worktree as W
from .. import agent_brief as AB
from .. import prompts as P
from . import sites

NAME = "approvals"
#: The CLI and MCP faces of filing an ask (the declared tool table pins them, see
#: tests/test_approvals_hints.py), so the refusal never names a tool that does not exist.
CLI_ASK = "ddflow approvals ask"
MCP_ASK = "ddflow_session action=ask"
#: What a refusal prints before an ask exists: ``--approval request`` files one.
PLACEHOLDER = "ID"
_ID = re.compile(r"Q[0-9a-f]{10}")
#: Text a rendered route must keep, whatever a project's override says: the way back to an
#: answer. An override that drops it is ignored, never half-applied.
_MUST_NAME = ("--approval", "ddflow approvals ask")


#: What a typed-only (tier-3) act says where no typed answer is read: a reply there is never found.
TYPED_ONLY_ELSEWHERE = (
    "In any other harness no chat answer counts for this act: the operator runs the command "
    "themselves at their own terminal."
)


def terminal_answer(ask_id: str, min_level: int, *, repo: Path | str | None = None) -> str:
    """How the operator answers one approval request at their terminal: every text that names it
    asks here. An answer there proves level L1; an act that needs more (tier 3) is refused with it."""
    at = f" --repo {shlex.quote(str(repo))}" if repo else ""
    if min_level > sites.L1:
        return (
            "this tier-3 act cannot be approved with a command: the operator runs the act themselves "
            f"at their own terminal (`ddflow approvals show {ask_id}{at}` names it)"
        )
    return f"`ddflow approvals approve {ask_id}{at} --digest DIGEST`"


#: What goes with a posted request, whoever posts it: its deadline and what waits (r-no-silent-limbo),
#: and how to learn of the answer without stopping. The `route` sections say the same.
WHILE_OPEN = (
    "Say when it expires and what waits for it. Wait in the background with "
    "`ddflow wait --approval {id}`; with no background jobs, look at `ddflow approvals show {id}` "
    "between steps, and wait in the foreground only when nothing else is left to do. While it is "
    "open, repeat it at the end of your turn. A turn that ends with it open leaves the way to resume: "
    "`ddflow pause ITEM --note 'waits for the operator' --next 'ddflow wait --approval {id}'` "
    "(ITEM is the task that waits)."
)


def typed_only(ask_id: str, digits: str, record: str, *, repo: Path | str | None = None) -> str:
    """The whole route of an act only a TYPED answer counts for (tier 3, opted in on the host):
    the refusal, `approvals ask` and the relay all say this. ``record`` attests the answer."""
    text = (
        f"Post what `ddflow approvals show {ask_id}` prints to the person now, in a plain message, "
        f"digest included, and keep working. {WHILE_OPEN.format(id=ask_id)} Where your driver delta "
        f"says ddflow reads typed answers, they type `approve {ask_id} <first {digits}digest "
        f"characters>` (or `deny ...`) in their own chat; then run `{record}`, which records it. An "
        f"AskUserQuestion answer is not accepted for this act. {TYPED_ONLY_ELSEWHERE}"
    )
    return _name_repo(text, repo) if repo else text


#: Used when no template renders: a refusal is never left without its route. The same steps, in
#: the same order, as the shipped `route` section.
_FALLBACK = (
    "This is the operator's act, not yours. `--approval request` files the ask if none exists. Run "
    "`ddflow approvals ask {id}` (MCP: `ddflow_session action=ask`), post what it returns in a "
    "plain message and keep working. " + WHILE_OPEN + " A subagent hands it to its parent. "
    "Open your question tool only when nothing else is left to do and your driver delta says ddflow "
    "reads its answers. After an answer in the chat run "
    "`ddflow approvals attest {id}`, which records it (an answer given in the terminal is recorded "
    "already), then re-run this command with "
    "`--approval {id}`."
)


def clean_id(ask_id: str | None) -> str:
    """``ask_id`` when it is a well-formed ask id, else the placeholder: an id comes from
    the log and a refusal is read by an agent, so nothing else is ever printed in its place."""
    return ask_id if ask_id and _ID.fullmatch(ask_id) else PLACEHOLDER


def _section(name: str, repo: Path | None, overrides: dict[str, str] | None) -> str:
    text = P.resolve(NAME, repo, overrides).text
    return dict(AB.split(text)).get(name, "").strip()


#: A `` `ddflow ...` `` follow-up command in a route (the verbatim line the agent re-runs),
#: matched only when it never carries a ``--repo``: a command that already names one keeps it.
_CMD = re.compile(r"`ddflow [^`]*`")
#: The command inside one: what `ddflow pause` keeps for whoever resumes.
_LATER = re.compile(r"--next '(ddflow [^']*)'")


def _name_repo(text: str, repo: Path | str) -> str:
    """Name ``repo`` in every ``ddflow ...`` follow-up command the route tells an agent to run.

    A request is filed in the event log of the repo its command ran under, and ``approvals
    ask``/``attest``/``wait`` reach it only when repeated with the same ``--repo``: re-run
    without one, from the agent's own checkout, they answer ``no ask ID`` (Bce739b2ffe). The
    MCP form needs no flag (the server is already bound to one repo). The repo flag is
    appended at the END of the command, so the subcommand the caller names (``ddflow approvals
    ask`` and friends) stays reading as itself; it is shell-quoted (a root with a space or a
    metacharacter must not split the copyable command) and inserted from a ``Path`` ddflow
    resolved, never from agent free text."""
    quoted = shlex.quote(str(repo))

    # A callable replacement: a string here would be read by `re.sub` for ``\g``/``\1``/
    # backslash escapes, and a repo root containing a backslash would corrupt the command.
    def _add(m: re.Match[str]) -> str:
        span = m.group(0)
        later = _LATER.search(span)  # a command kept for later is run from anywhere too
        outer = span if later is None else span[: later.start()] + span[later.end() :]
        if later and "--repo" not in later[1]:
            kept = shlex.quote(f"{later[1]} --repo {quoted}")
            span = f"{span[: later.start()]}--next {kept}{span[later.end() :]}"
        return span if "--repo" in outer else span[:-1] + f" --repo {quoted}`"

    return _CMD.sub(_add, text)


#: Wording that tells a reader to answer the request themselves: never in a route, whoever
#: wrote the template. (The words grant nothing; this keeps them from pointing the wrong way.)
_FORBIDDEN = ("approvals approve", "ddflow approve", "self-approve", "yourself", "approve it")
_FLAG = re.compile(r"--approval[ =]+[`'\"]*([^\s`'\".,;:)]+)")
#: A route is prose: shell syntax in it is how a second command rides along with the first.
_SHELLISH = re.compile(r"[;|&$<>\\\n\r]|\becho\b|\beval\b")
#: Anything shaped like an ask id: only the bound one may appear in a route.
_ANY_ID = re.compile(r"\bQ[0-9a-f]{10}\b")


def _sound(out: str, ident: str, need: str) -> bool:
    """Whether a rendered route keeps the way back to the answer and names only ``ident``.

    Every ``--approval X`` in it must be the bound id, so a template cannot send the agent
    to spend another request's answer, and it must not tell the agent to answer for the
    operator. A text that fails is never half-used."""
    low = out.lower()
    return (
        bool(out)
        and all(m in out for m in _MUST_NAME)
        and all(f not in low for f in _FORBIDDEN)
        and not _SHELLISH.search(out)
        and (ident == PLACEHOLDER or re.search(rf"`ddflow approvals ask {ident}`", out))
        and bool(flags := _FLAG.findall(out))
        and all(m in (ident, need) for m in flags)
        and need in flags
        and all(m == ident for m in _ANY_ID.findall(out))
        and out.count("ddflow approvals ask") == 1
        and out.count("--approval") == len(flags)
    )


def _render(
    name: str,
    repo: Path | None,
    overrides: dict[str, str] | None,
    *,
    ident: str,
    need: str = "",
    **vars: str,
) -> str:
    # The project's text first, the shipped text if it is unusable. A route stays about as
    # long as the shipped one (twice it at most), so it cannot swamp a lean-charter brief.
    try:
        shipped = P.render(_section(name, None, None), **vars).strip()
    except (P.TemplateError, OSError):
        return ""  # no shipped words to measure by: the caller's code fallback speaks
    for where, ov in ((repo, overrides), (None, None)):
        try:
            out = P.render(_section(name, where, ov), **vars).strip()
        except (P.TemplateError, OSError):
            continue
        if len(out) <= 2 * len(shipped) and _sound(out, ident, need or ident):
            return out
    return ""


def _configured_wait(repo: Path | None) -> int:
    """The effective ``agent.ask_wait_s`` for ``repo`` (else this process's repo): every layer
    (file, local, environment) read, the shipped default when none can be read."""
    try:
        root = repo if repo is not None else W.repo_root(Path.cwd())
    except (W.GitError, OSError):
        root = None  # no repository: the environment layer still applies
    try:
        return Config.load(root).agent.ask_wait_s
    except (OSError, ValueError):
        return Config().agent.ask_wait_s


def route(
    ask_id: str | None = None,
    *,
    repo: Path | None = None,
    overrides: dict[str, str] | None = None,
    wait_s: int | None = None,
) -> str:
    """The sentence a refusal ends with: how the operator's answer reaches this command.

    ``wait_s`` is the ``--timeout`` of the wait it names (``agent.ask_wait_s``; the default
    when a caller has no config): under a harness's shell limit, so the wait is not killed."""
    ask = clean_id(ask_id)
    wait_s = min(max(_configured_wait(repo) if wait_s is None else wait_s, 1), ASK_WAIT_MAX_S)
    # No ask yet: the way to file one is `--approval request`, so the text says that.
    section = "route" if ask != PLACEHOLDER else "route_new"
    text = _render(
        section,
        repo,
        overrides,
        ident=ask,
        need="request" if section == "route_new" else ask,
        ask_id=ask,
        ask_wait_s=str(wait_s),
    ) or _FALLBACK.format(id=ask)
    return _name_repo(text, repo) if repo is not None else text


def driver_line(repo: Path | None = None, overrides: dict[str, str] | None = None) -> str:
    """The one line a driver or brief carries about operator-only acts."""
    return _render("driver", repo, overrides, ident=PLACEHOLDER)
