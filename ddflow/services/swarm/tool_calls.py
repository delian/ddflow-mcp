"""Reading one tool call of a harness's hook payload: its arguments, the files it may write,
and whether it runs a shell command `lanehooks_check` can judge. Data only: nothing here reads a
lease or refuses a write."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from typing import Any

from ...config import Config
from .. import harnessreg

#: Keys a tool call's input may carry a file path under (Claude, opencode/kilo, Gemini).
PATH_KEYS = ("file_path", "filePath", "path", "notebook_path", "filepath")
#: Keys a tool call carries its arguments under (``toolArgs`` is Copilot's, ``toolInput`` is Grok's).
ARG_KEYS = ("tool_input", "toolArgs", "toolInput", "args")
#: The Copilot tools that write files. Its hook has no matcher, so reads arrive too: judging
#: one would refuse it, and under a lazy lease would lock the file it only read.
COPILOT_WRITE_TOOLS = ("create", "edit", "str_replace_editor", "apply_patch")
#: Tool names that only read are descriptor data (`[hooks] read_tools` of each harness): see
#: `known_read_tools`. A read names a path too, and judged like a write it would be refused now
#: that the deny reply is printed; hooks that send every call (no matcher) deliver reads.
#: Tool names whose `command` is a shell line judged against `[hooks].forbidden_commands`
#: (compared lower-cased): the built-in shell tools (the names `hooks run pre_tool` starts from)
#: and every `[hooks] shell_tools` a harness descriptor declares, and the project's `[hooks].shell_tools`, so a new agent's shell tool is data.
SHELL_TOOLS = ("bash", "run_shell_command", "shell")


def known_read_tools(extra: Collection[str] = ()) -> frozenset[str]:
    """The read-only tool names, lower-cased: every descriptor's `[hooks] read_tools` and ``extra``."""
    return frozenset(
        (
            *(t.lower() for t in extra),
            *(t.lower() for h in harnessreg.load() if h.hooks for t in h.hooks.read_tools),
        )
    )


def _declared(key: str) -> frozenset[str]:
    """The tool names every descriptor's `[hooks]` ``key`` lists, lower-cased."""
    return frozenset(t.lower() for h in harnessreg.load() if h.hooks for t in getattr(h.hooks, key))


def shell_tools(extra: Collection[str] = ()) -> frozenset[str]:
    """The shell tool names, lower-cased: built-ins, descriptors', and ``extra`` (`[hooks].shell_tools`)."""
    return frozenset(
        (
            *SHELL_TOOLS,
            *(t.lower() for t in extra),
            *_declared("shell_tools"),
            *_declared("schedule_tools"),  # a scheduled shell line is a shell line
        )
    )


#: The tools whose arguments are a patch: Codex, Kilo, Copilot ``apply_patch``; opencode ``patch``.
PATCH_TOOLS = ("apply_patch", "patch")
#: A patch line naming a file it writes, once trimmed. The clients accept more than the grammar
#: says: indented headers (opencode 2.4.1), no space after the colon (Kilo 7.8.40).
PATCH_HEADER = re.compile(r"\*\*\* (?:Add File|Update File|Delete File|Move to):(.*)")
#: What those JavaScript clients trim (`String.trim`), from a header line and from its path.
JS_SPACE = "\t\n\v\f\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff" + "".join(
    map(chr, range(0x2000, 0x200B))
)


class Unreadable(str):
    """In place of the paths of a call that writes what cannot be read from it (a patch naming no
    file, scheduled code): refused, never "writes nothing". The value says why. Told apart by
    its type, so no file name a call carries can be taken for it."""


UNREADABLE_PATCH = Unreadable(
    "no file the patch writes can be read from it, so it cannot be checked. Name each file in a "
    "`*** Add File: <path>` (or Update File, Delete File, Move to) line"
)


def _tool_of(payload: Mapping[str, Any]) -> str:
    return str(payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "")


def tool_args(payload: Any) -> dict[str, Any]:
    """A tool call's arguments, under the first of ``ARG_KEYS`` present. They may be an object
    or a JSON string (Copilot's docs show both); {} when neither reads as an object."""
    if not isinstance(payload, dict):
        return {}
    inp = next((payload[k] for k in ARG_KEYS if k in payload), None)
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except (ValueError, RecursionError):
            return {}
    if not isinstance(inp, dict):
        return {}
    action = inp.get("action")
    if isinstance(action, dict) and action.get("type") == "shell":
        if _tool_of(payload).lower() in _declared("schedule_tools"):
            # the line that will run: it wins over any other `command` of the call
            return {**inp, "command": action.get("command")}
    return inp


def _patch_files(texts: Collection[Any]) -> list[str]:
    """The files the patch texts among ``texts`` write."""
    lines = (line for t in texts if isinstance(t, str) for line in t.split("\n"))
    headers = (PATCH_HEADER.match(line.strip(JS_SPACE)) for line in lines)
    return [name for m in headers if m and (name := m[1].strip(JS_SPACE))]


def _copilot_paths(
    payload: dict[str, Any], inp: dict[str, Any], tool_name: str, write_tools: Collection[str]
) -> list[str] | None:
    """The paths of a Copilot call: [] for a tool that does not write, the patch's headers for
    ``apply_patch``; None to read the paths from the arguments like any other dialect."""
    is_writer = tool_name in (*COPILOT_WRITE_TOOLS, *write_tools)
    is_editor_view = tool_name == "str_replace_editor" and inp.get("command") == "view"
    if not is_writer or is_editor_view:
        return []
    if tool_name == "apply_patch":
        if named := _patch_files(inp.values() if inp else (payload["toolArgs"],)):
            return named
    return None


def _unreadable_schedule(tool: str, inp: Mapping[str, Any]) -> str:
    """Why a scheduling call would run something no guard can read, or "": a shell line is
    judged as a command, and a prompt's own tool calls are judged when it runs."""
    if tool in _declared("unseen_tools"):
        return "it runs a stored action the call does not carry, so it cannot be judged"
    if tool not in _declared("schedule_tools"):
        return ""
    action = inp.get("action")
    kind = action.get("type") if isinstance(action, dict) else None
    if kind == "prompt" or (kind == "shell" and isinstance(inp.get("command"), str)):
        return ""
    return "only a scheduled prompt or shell command line can be judged, so this one cannot be"


def paths_of(
    payload: Any,
    write_tools: Collection[str] = (),
    args: dict[str, Any] | None = None,
    tool: str = "",
    write_paths: Mapping[str, Collection[str]] | None = None,
    read_tools: Collection[str] = (),
) -> list[str]:
    """File paths a tool call may write, read from its arguments (`tool_args`) and, for a patch
    tool, from the patch's headers (Copilot's may be a bare text). A patch call that names no
    file, or carries a patch text that names none, holds ``UNREADABLE_PATCH``."""
    inp = tool_args(payload) if args is None else args
    tool_name = (
        str(payload.get("tool_name") or payload.get("toolName") or "")
        if isinstance(payload, dict)
        else ""
    ) or tool
    if tool_name.lower() in known_read_tools(read_tools):
        return []
    if why := _unreadable_schedule(tool_name.lower(), inp):
        return [Unreadable(why)]
    if isinstance(payload, dict) and "toolArgs" in payload:
        named = _copilot_paths(payload, inp, tool_name, write_tools)
        if named is not None:
            return named
    patch = tool_name.lower() in PATCH_TOOLS or "patchText" in inp
    # codex puts the patch text in `command`, opencode and Kilo in `patchText`
    named = _patch_files(inp.values()) if patch else []
    by_tool = {name.lower(): found for name, found in (write_paths or {}).items()}
    keys = (*PATH_KEYS, *by_tool.get(tool_name.lower(), ()))
    named += [str(inp[k]) for k in keys if isinstance(inp.get(k), str) and inp[k]]
    return [*_unreadable_patch(inp, named), *named] if patch else named


def _unreadable_patch(inp: Mapping[str, Any], named: list[str]) -> list[str]:
    """``[UNREADABLE_PATCH]`` for a patch call that names no file, or carries a patch text that
    names none: that text is what gets written, so a path beside it says nothing about it. A call
    without one (Hermes's replace mode) is read by its path."""
    texts = [inp[k] for k in ("patch", "command") if inp.get(k)]
    texts += [inp["patchText"]] if "patchText" in inp else []
    unread = not named or any(not _patch_files((text,)) for text in texts)
    return [UNREADABLE_PATCH] if unread else []


def unjudged_shell_call(tool: str, args: Mapping[str, Any], cfg: Config) -> str:
    """Why this call of a shell tool runs a command `[hooks].forbidden_commands` cannot read,
    or "": a `restart` reruns a command the call does not carry (Kilo's background_process), and
    a `command` that is not a string is no line to judge. "" when nothing is forbidden."""
    command = args.get("command")
    if not cfg.hooks.forbidden_commands:
        return ""
    if str(args.get("action")).lower() == "restart":
        why = "restart runs a command this guard cannot see: stop it and start it with the command"
    elif command is not None and not isinstance(command, str):
        why = "its command is not a string, so it cannot be judged"
    else:
        return ""
    return f"ddflow: the {tool} call is refused; {why} ([hooks].forbidden_commands)."
