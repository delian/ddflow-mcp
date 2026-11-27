"""Agent-hook installation and status rendering behind :mod:`ddflow.api.setup.hooks`.

B42077e0ffd keeps these cohesive helpers beside the hook dispatcher while the original
module retains their established names for existing setup imports.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...services import claudehooks as CH
from ...services import enforce as E
from ...services import harnessreg as HR
from ...services import hookwriters as HW
from ...services import launchers as LA


def _hook_line(name: str, armed) -> str:
    """`<name> hook: installed|NOT installed`, and how -- or why not -- when it is not
    ddflow's own hook file, where an operator would otherwise look for it."""
    line = f"{name} hook: {'installed' if armed.via else 'NOT installed'}"
    return f"{line} -- {armed.detail}" if armed.detail else line


def _hook_remedy(armed, check: str) -> str:
    """How to arm `ddflow hooks <check>`. Over a pre-commit-framework hook, `armed.remedy`
    is about the config: `hooks install` refuses a foreign hook, and an edit to the
    generated file is lost at the next `pre-commit install` (B259fd32dbd)."""
    if armed.remedy:
        return armed.remedy
    if check == "check-msg":
        return (
            'Run `ddflow hooks install`, or add `ddflow hooks check-msg "$1"` to '
            "your own commit-msg hook"
        )
    return "Run `ddflow hooks install`"


def _state_line(known: tuple[bool | None, str], missing: str) -> str:
    """One hook's status from its `claudehooks.state_spec` result: installed, UNKNOWN
    (with why), or `missing`."""
    on, why = known
    if on is None:
        return f"UNKNOWN -- {why}"
    return "installed" if on else missing


def _hook_spec(agent: str, name: str) -> CH.HookSpec | None:
    """`CH.spec(agent, name)` without its KeyError: only claude carries the
    session-start/pre-compact/pre-tool hooks, so a non-claude default harness has none."""

    for h in CH.HOOKS:
        if h.agent == agent and h.name == name:
            return h
    return None


def _prompt_hook_line(repo: Path) -> str:

    return "; ".join(
        f"{HR.title_of(h.agent)}: {_state_line(CH.state_spec(repo, h), 'not installed')}"
        for h in CH.HOOKS
        if h.name == "prompt"
    )


def _precompact_line(repo: Path) -> str:
    h = _hook_spec(HR.default_id(), "pre-compact")
    if h is None:
        return "not installed (ddflow has no PreCompact hook for this harness)"
    return _state_line(CH.state_spec(repo, h), f"not installed (`ddflow hooks install {h.flag}`)")


def _pretool_line(repo: Path) -> str:

    h = _hook_spec(HR.default_id(), "pre-tool")
    if h is None:
        return "not installed (ddflow has no PreToolUse hook for this harness)"
    return _state_line(
        CH.state_spec(repo, h),
        f"not installed (`ddflow hooks install {h.flag}` refuses pkill, git stash, git push and "
        "force flags before they run)",
    )


def _agent_hooks(repo: Path, action: str, *, claude: bool, gemini: bool) -> list[str]:
    """Install or remove every table hook of the named harnesses (`claudehooks.HOOKS`)."""

    want = {"claude": claude, "gemini": gemini}
    msgs: list[str] = []
    for h in CH.HOOKS:
        if not want.get(h.agent):
            continue
        if action != "install":
            msgs.append(CH.uninstall_spec(repo, h))
            continue
        msgs.append(CH.install_spec(repo, h))
        # Said once, after the first hook: every line points where this one does.
        if h.name == "session-start" and (note := E.redirect_note(CH.command(h))):
            msgs.append(note)
    return msgs


def _agent_hooks_outcome(
    repo: Path, action: str, claude: bool, gemini: bool, harness: str
) -> O.Outcome:
    """`hooks install|uninstall` for the agents' own hooks: the Claude/Gemini flags and any
    harness the descriptors name, all of them when given together (the first problem
    stops the rest and is the answer)."""
    msgs: list[str] = []
    if claude or gemini:
        try:
            msgs += _agent_hooks(repo, action, claude=claude, gemini=gemini)
        except CH.NewerSettings as exc:  # a newer ddflow's entry: upgrade, not a failure
            return O.refused("hooks", str(exc), message=str(exc), installed=E.installed(repo))
        except CH.SettingsError as exc:
            return O.failed("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    if harness:
        got = _harness_hooks(repo, action, harness)
        if got.exit != O.OK:
            return got
        msgs.append(got.data["message"])
    return O.ok(
        "hooks",
        message="\n".join(msgs),
        installed=E.installed(repo),
        **({"session_hook": CH.installed(repo)} if claude or gemini else {}),
    )


def _harness_hooks(repo: Path, action: str, harness: str) -> O.Outcome:
    """`hooks install|uninstall --harness <id>` for an agent the descriptor names: the writer
    its hook style selects (`services.hookwriters`); a style with no writer is refused."""
    h = HR.get(harness)
    if h is None:
        return O.failed("hooks", f"no harness {harness!r}; known: {', '.join(HR.ids())}")
    try:
        msgs = HW.apply(repo, h, action)
    except HW.Unsupported as exc:
        why = f"no hook writer for harness {harness!r} yet: {exc}"
        return O.failed("hooks", why, message=why, installed=E.installed(repo))
    except CH.NewerSettings as exc:
        return O.refused("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    except CH.SettingsError as exc:
        return O.failed("hooks", str(exc), message=str(exc), installed=E.installed(repo))
    return O.ok("hooks", message="\n".join(msgs), installed=E.installed(repo))


def _hooks_status(repo: Path, cfg) -> O.Outcome:
    """What is installed, and whether the installed hook and the policy agree."""

    commit_hook = E.armed(repo, "pre-commit")
    on = bool(commit_hook.via)
    mode = cfg.enforce.commit_without_lease
    # The two halves must AGREE or neither enforces anything, and each mismatch reads
    # differently: a hook with a `warn` policy reports and allows, while a `block` policy
    # with no hook is a rule nothing applies.
    note = ""
    if on and mode == "warn":
        note = (
            "\n\nNOTE: the hook is installed but the policy is 'warn', so it reports and "
            "allows. Set it to 'block' to refuse."
        )
    elif not on and mode == "block":
        # Over a pre-commit-framework hook a hook IS installed; what is missing is ddflow's
        # check in it, and "no hook" would send the operator to reinstall the framework.
        missing = (
            "NO HOOK RUNS ddflow's check (the pre-commit framework's hook does not)"
            if commit_hook.framework
            else "NO HOOK IS INSTALLED"
        )
        note = (
            f"\n\nNOTE: the policy is 'block' but {missing}, so nothing enforces "
            f"it. {_hook_remedy(commit_hook, 'check-commit')}."
        )
    start = _hook_spec(HR.default_id(), "session-start")
    if start is None:
        known = (False, "")
        session_line = "not installed (ddflow has no SessionStart hook for this harness)"
    else:
        known = CH.state_spec(repo, start)
        session_line = _state_line(
            known,
            f"not installed (`ddflow hooks install {start.flag}` puts the brief in every session)",
        )
    session = known[0]
    msg_armed = E.armed(repo, "commit-msg")
    msg_hook = bool(msg_armed.via)
    trailer_line = _hook_line("commit-msg", msg_armed)
    if cfg.enforce.require_item_trailer and not msg_hook:
        # The rule lives in the commit-msg hook now; a required trailer with no hook
        # to check it is a rule nothing applies (roborev 827).
        trailer_line += (
            " -- but [enforce].require_item_trailer is ON, so NOTHING checks it. "
            f"{_hook_remedy(msg_armed, 'check-msg')}."
        )
    # The SessionStart/PreCompact/PreToolUse hook specs come from the DEFAULT harness
    # (`CH.spec(HR.default_id(), ...)`), so their label must follow the same source rather
    # than hard-coding one harness (bug B-setup-hooks-status-claude-label).
    hr_title = HR.title_of(HR.default_id())
    message = (
        f"{_hook_line('pre-commit', commit_hook)}\n"
        f"policy [enforce].commit_without_lease = {mode!r}{note}\n"
        f"{trailer_line}\n"
        f"{hr_title} SessionStart hook: {session_line}\n"
        f"{hr_title} PreCompact hook: {_precompact_line(repo)}\n"
        f"{hr_title} PreToolUse hook: {_pretool_line(repo)}\n"
        f"prompt capture hook: {_prompt_hook_line(repo)}"
    )

    dangling = LA.findings(repo)
    if dangling:
        message += "\nDANGLING LAUNCHER: " + "\nDANGLING LAUNCHER: ".join(
            d.render() for d in dangling
        )
    data = {
        "installed": on,
        "policy": mode,
        "session_hook": session,
        "trailer_hook": msg_hook,
        # How each is armed: "ddflow", "pre-commit", "pre-commit legacy", or "".
        "armed_via": {"pre-commit": commit_hook.via, "commit-msg": msg_armed.via},
        "dangling": [d.render() for d in dangling],
        "message": message,
    }
    if on or mode == "off":
        return O.ok("hooks", **data)
    return O.nothing("hooks", message, **data)
