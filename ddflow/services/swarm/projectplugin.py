"""The PROJECT-level plugin for opencode-style harnesses (kilo, opencode) (XA-opencode-project-plugin).

These harnesses have no command-hook file: their hooks are JavaScript plugins. The lane-private
plugin (``lanehooks_plugin``) only judges a tool call for one lane; nothing a project installs
reached ``ddflow hooks run``, so an interactive session got no session-start brief, no prompt
capture, no in-flight note on compaction and no ``stop --auto`` at its end. This plugin routes
the descriptor's events to ``ddflow hooks run <canonical> --harness <id>`` with ddflow's
canonical stdin (``session_id``, ``prompt``, ``cwd``, ``source``), so the descriptor's own
``sessionID`` spelling never has to be read.

Executable code, so it is shown to the operator as a diff and approved once per TEMPLATE
(``digest``): the launch argv list, the harness id and the event names are data (JSON literals), never
code (the plugin runs no shell). It fails open (a ddflow that cannot run never blocks the turn it observes) and only the
stop reply can act: a ``{"continue": "<prompt>"}`` reply re-prompts the session through the
host's ``session.promptAsync`` (the continuation mechanism of P-agent-parity.continuation).
``pre_tool`` is routed too (XA-project-plugin-deny): ``hooks run pre_tool`` exits 2 with the
reason on stderr when the call breaks ``[hooks].forbidden_commands`` or the agent's lease
(the descriptor's ``deny = "exit2"``), and the plugin throws that reason, which the host
(``block = "throw"``) turns into a refused tool call. Any other exit, or a ddflow that cannot
start, allows the call. That opencode 2.4.1 and kilo 7.8.40 load this file and refuse on the
throw was observed against a stand-in model on localhost (B50054d14aa); it is not re-checked for
later client versions, and the descriptors still mark the deny unverified.
``post_tool`` is not routed.

One file serves both plugin APIs (B50054d14aa): kilo and opencode 1.x take the default export's
``server`` (the function whose hooks use the descriptor's event names); opencode 2.x takes its
``setup``, which registers ``tool.hook("execute.before")``, the session hooks ``prompt`` and
``experimental.idle`` and the event stream. Those 2.x names are the client's API, not ddflow
settings; the descriptor still decides which canonical events are routed. A compaction is taken
from the stream too: 2.x calls its ``compaction`` hook when it prepares a summary in the
background, and puts that in place an hour later or never (B665d00fbe3).
"""

from __future__ import annotations

import difflib
import json
import re
import stat
from pathlib import Path
from typing import Any

from ...adapters import entropy as ENT
from ...adapters import fs as FS
from ...adapters import proc as PROC
from ...config_sections.hooks import HooksConfig
from ...core.digest import content_digest
from ...infra.fsio import atomic_write, replace_path
from .. import approval, harnessreg
from ..approvals.canon import Canon
from ..settings_recording import recording
from .pluginask import ASK

#: Bump when the template text changes: an approval names the digest of the TEMPLATE.
VERSION = 7
FILE_NAME = "ddflow-project-hook.js"
#: The line that marks a file as ours: uninstall never removes a file without it.
MARKER = "// ddflow project hook"
#: The canonical events the plugin routes (the rest of the descriptor's events are not).
ROUTED = ("session_start", "prompt", "pre_tool", "pre_compact", "stop", "session_end")
_LAUNCH, _HARNESS, _EVENTS = "__DDFLOW_LAUNCH__", "__DDFLOW_HARNESS__", "__DDFLOW_EVENTS__"
_TIMEOUT = "__DDFLOW_TIMEOUT__"
_SESSION_VAR = "__DDFLOW_SESSION_VAR__"

# The template is written in three parts joined at the end, so that each of its log lines is in a
# string of its own: tests/test_remedy_texts.py reads a JS template literal as a command in
# backticks, and approves such a line (it is a log prefix, not advice) only one per string. The
# joined text is what a person consents to (`digest`): moving a split point changes nothing.
_HEAD = """// ddflow project hook v7 -- written and removed by `ddflow hooks install|uninstall --harness <id>`.
// Routes the session events to `ddflow hooks run <event> --harness <id>` (ddflow's canonical stdin).
// A ddflow that cannot run never blocks the turn it observes (fails open); only a stop reply of
// {"continue": "<prompt>"} acts: it re-prompts the session (session.promptAsync); and a pre_tool
// check that exits 2 throws its reason, which refuses the tool call.
import { spawn, spawnSync } from "node:child_process";

const LAUNCH = __DDFLOW_LAUNCH__;
const HARNESS = __DDFLOW_HARNESS__;
const EVENTS = __DDFLOW_EVENTS__;
const TIMEOUT_MS = __DDFLOW_TIMEOUT__;
const SESSION_VAR = __DDFLOW_SESSION_VAR__;

"""

_SHARED_AND_1X = """
// The session events wait for their hook, so that none is lost when the client exits.
function launch(event, payload) {
  // No shell: each candidate is an argv array (data); the first that can start answers.
  for (const c of LAUNCH) {
    try {
      const r = spawnSync(c.argv[0], [...c.argv.slice(1), event, "--harness", HARNESS], {
        input: JSON.stringify(payload),
        encoding: "utf8",
        timeout: TIMEOUT_MS,
        killSignal: "SIGKILL", // a hook that ignores SIGTERM would hold the client all the same
        env: { ...process.env, ...(c.env || {}) },
      });
      if (r.error && r.error.code === "ETIMEDOUT") return null; // the wait is spent: no second one
      if (r.error) continue;
      return r;
    } catch (e) {}
  }
  return null;
}

function run(event, payload) {
  const r = launch(event, payload);
  return r && r.status === 0 ? (r.stdout || "").trim() : "";
}

// Throws when the pre_tool check refuses (exit 2); anything else, or no ddflow, allows the call.
async function guard(sessionID, tool, args, cwd) {
  const input = JSON.stringify({
    session_id: sessionID || "",
    tool_name: tool || "",
    tool_input: args || {},
    cwd,
  });
  for (const c of LAUNCH) {
    const argv = [...c.argv, "pre_tool", "--harness", HARNESS];
    const r = await ask(argv, input, { ...process.env, ...(c.env || {}) });
    if (r.error && r.error.code !== "ETIMEDOUT") continue; // it could not run: the next one
    if (r.status === 2) throw new Error((r.stderr || "").trim() || "ddflow: refused");
    return;
  }
}

// The continuations sent and not yet seen again, per session. They come back through the prompt
// hook, and reporting one as the operator's would restart ddflow's count of continuations.
const sent = new Map();

function echoed(session_id, text) {
  const queue = sent.get(session_id) || [];
  const at = queue.indexOf(text);
  if (at < 0) return false;
  queue.splice(at, 1);
  if (!queue.length) sent.delete(session_id);
  return true;
}

// Recorded before the send (the prompt hook can run inside it) and dropped when the send fails.
async function deliver(session_id, text, send) {
  const queue = sent.get(session_id) || [];
  sent.set(session_id, [...queue, text].slice(-4));
  try {
    await send();
  } catch (e) {
    echoed(session_id, text);
    console.error(`ddflow project hook: the continuation was not sent: ${e}`);
  }
}

function nextPrompt(session_id, cwd) {
  try {
    const parsed = JSON.parse(run("stop", { session_id, cwd }));
    if (parsed && typeof parsed.continue === "string") return parsed.continue;
  } catch (e) {}
  return "";
}

function prompted(session_id, prompt, cwd) {
  if (!echoed(session_id, prompt)) run("prompt", { session_id, prompt, cwd });
}

export const DdflowProjectHook = async (ctx) => {
  const cwd = (ctx && (ctx.worktree || ctx.directory)) || process.cwd();
  const sid = (p) => (p && ((p.info && p.info.id) || p.sessionID)) || "";
  const handlers = {};
  handlers.event = async ({ event }) => {
    if (!event) return;
    const p = event.properties || {};
    if (event.type === EVENTS.session_start) {
      run("session_start", { session_id: sid(p), cwd, source: "startup" });
    } else if (event.type === EVENTS.stop) {
      const next = nextPrompt(sid(p), cwd);
      if (next && ctx && ctx.client && ctx.client.session && ctx.client.session.promptAsync) {
        await deliver(sid(p), next, () =>
          ctx.client.session.promptAsync({
            path: { id: sid(p) },
            body: { parts: [{ type: "text", text: next }] },
          }),
        );
      }
    } else if (event.type === EVENTS.session_end) {
      sent.delete(sid(p));
      run("session_end", { session_id: sid(p), cwd });
    }
  };
  if (EVENTS.prompt) {
    handlers[EVENTS.prompt] = async (input, output) => {
      const parts = (output && output.parts) || [];
      const prompt = parts.filter((x) => x && x.type === "text").map((x) => x.text).join("\\n");
      prompted((input && input.sessionID) || "", prompt, cwd);
    };
  }
  if (EVENTS.pre_tool) {
    handlers[EVENTS.pre_tool] = async (input, output) => {
      await guard(input && input.sessionID, input && input.tool, output && output.args, cwd);
    };
  }
  if (SESSION_VAR) {
    // Names the conversation to a `ddflow` run in this shell, for a client that does not itself.
    handlers["shell.env"] = async (input, output) => {
      if (input && input.sessionID && output && output.env) output.env[SESSION_VAR] = input.sessionID;
    };
  }
  if (EVENTS.pre_compact) {
    handlers[EVENTS.pre_compact] = async (input, output) => {
      const out = run("pre_compact", { session_id: (input && input.sessionID) || "", cwd });
      if (out && output && Array.isArray(output.context)) output.context.push(out);
    };
  }
  return handlers;
};

"""

_SETUP_2X = """// opencode 2.x: only a default export {id, setup} loads, with other hook names and shapes.
async function setup(ctx) {
  // kilo calls this too, with none of these: there `server` does the work
  if (!ctx.tool && !ctx.session && !ctx.event) return;
  const cwd = (ctx && ctx.location && ctx.location.directory) || process.cwd();
  // each hook stands alone: one this build lacks must not take the others with it
  const register = async (name, add) => {
    try {
      await add();
    } catch (e) {
      console.error(`ddflow project hook: no ${name} hook in this opencode; it is not routed.`);
    }
  };
  const hook = (name, fn) => register(name, () => ctx.session.hook(name, fn));
  if (EVENTS.pre_tool) {
    await register("execute.before", () =>
      ctx.tool.hook("execute.before", async (e) => guard(e.sessionID, e.tool, e.input, cwd)),
    );
  }
  const started = new Set();
  const start = (session_id) => {
    if (!EVENTS.session_start || !session_id || started.has(session_id)) return;
    started.add(session_id);
    run("session_start", { session_id, cwd, source: "startup" });
  };
  // session.created can precede the plugin's load, so the first prompt starts the session too
  await hook("prompt", async (e) => {
    start(e.sessionID);
    if (EVENTS.prompt) prompted(e.sessionID, (e.prompt && e.prompt.text) || "", cwd);
  });
  if (EVENTS.stop) {
    await hook("experimental.idle", async (e) => {
      const next = nextPrompt(e.sessionID, cwd);
      if (!next) return;
      await deliver(e.sessionID, next, () =>
        ctx.session.prompt({ sessionID: e.sessionID, text: next }),
      );
    });
  }
"""

_EVENTS_2X = """  if (EVENTS.session_start || EVENTS.session_end || EVENTS.pre_compact) {
    (async () => {
      try {
        for await (const ev of ctx.event.subscribe()) {
          const id = (ev && ev.data && ev.data.sessionID) || "";
          if (ev.type === "session.created") start(id);
          else if (ev.type === "session.deleted") {
            started.delete(id);
            sent.delete(id);
            if (EVENTS.session_end) run("session_end", { session_id: id, cwd });
          } else if (id && ev.type === "session.compaction.ended" && EVENTS.pre_compact) {
            // the summary is in place now; the "compaction" hook only says one is being prepared
            run("pre_compact", { session_id: id, cwd, trigger: ev.data.reason || "auto" });
          }
        }
      } catch (e) {
        console.error(`ddflow project hook: the event stream ended; session ends are lost, compactions too: ${e}`);
      }
    })();
  }
}

export default { id: "ddflow-project-hook", server: DdflowProjectHook, setup };
"""

TEMPLATE = _HEAD + ASK + _SHARED_AND_1X + _SETUP_2X + _EVENTS_2X


def digest() -> str:
    """What the operator approves: the template with its placeholders, version included."""
    return content_digest(TEMPLATE, "sha256")


def consent_subject(harness: str) -> str:
    return f"project-plugin:{harness}"


def consent_diff(data: str = "") -> str:
    """The plugin template as an added file: what the operator reads before approving, then the
    ``data_preview`` of what will be written into its placeholders (not part of the digest)."""
    lines = TEMPLATE.splitlines(keepends=True)
    diff = "".join(difflib.unified_diff([], lines, "/dev/null", f"project/{FILE_NAME}"))
    return f"{diff}\n{data}" if data else diff


def _esc(value: Any) -> str:
    # json.dumps output is a valid JS literal except U+2028/2029 in old engines: escape them.
    return json.dumps(value).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _check_inputs(launch: Any, harness: Any, events: Any, timeout_s: Any) -> None:
    """Refuse what the plugin cannot be written from: each is data that becomes a JS literal."""
    if (
        not isinstance(launch, list)
        or not launch
        or not all(
            isinstance(c, dict)
            and isinstance(c.get("argv"), list)
            and c["argv"]
            and all(isinstance(a, str) for a in c["argv"])
            for c in launch
        )
        or not isinstance(harness, str)
        or not harness
        or not isinstance(events, dict)
    ):
        raise ValueError(
            "the plugin needs the launch argv list, the harness id and its event names"
        )
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or timeout_s < 1:
        raise ValueError(
            f"the plugin's hook timeout must be a whole number of seconds >= 1, not {timeout_s!r}"
        )


def data_preview(
    launch: list[dict[str, Any]],
    harness: str,
    events: dict[str, str],
    timeout_s: int | None = None,
    session_var: str = "",
) -> str:
    """The values `render` writes into the placeholders, for the person to read before consenting.

    The consent digest covers the template only (a changed launcher path needs no new approval);
    this is what shows the data that goes with it. The same checks as `render` apply."""
    if timeout_s is None:
        timeout_s = HooksConfig().plugin_timeout_s
    _check_inputs(launch, harness, events, timeout_s)
    routed = {k: v for k, v in events.items() if k in ROUTED and isinstance(v, str) and v}
    return (
        "Data written into the plugin (not part of the approved digest):\n"
        f"  harness:  {harness}\n  launch:   {json.dumps(launch)}\n"
        f"  events:   {json.dumps(routed)}\n  timeout:  {timeout_s} s\n"
        + (f"  sets in shell commands: {session_var} (the session id)\n" if session_var else "")
    )


def render(
    launch: list[dict[str, Any]],
    harness: str,
    events: dict[str, str],
    timeout_s: int | None = None,
    session_var: str = "",
) -> str:
    """The plugin text for one project: JSON literals substituted for the five placeholders.

    ``events`` maps each canonical event to the harness's native name; only ``ROUTED`` ones
    are carried, so the file never names an event the descriptor does not declare. ``session_var``
    is the variable the plugin sets to the session id in each shell command; "" sets none."""
    if timeout_s is None:  # the config default: one definition, `[hooks].plugin_timeout_s`
        timeout_s = HooksConfig().plugin_timeout_s
    _check_inputs(launch, harness, events, timeout_s)
    routed = {k: v for k, v in events.items() if k in ROUTED and isinstance(v, str) and v}
    if not routed:
        raise ValueError(f"{harness}: its descriptor maps none of {', '.join(ROUTED)}")
    values = {
        _LAUNCH: _esc(launch),
        _HARNESS: _esc(harness),
        _EVENTS: _esc(routed),
        _TIMEOUT: str(timeout_s * 1000),
        _SESSION_VAR: _esc(session_var),
    }
    # one pass: a value that contains a marker is never substituted again
    return re.sub("|".join(values), lambda m: values[m.group()], TEMPLATE)


#: CLI names, approval-catalog verbs and the digest a revocation is recorded at.
GRANT_NAME = "project-plugin:"
REVOKE_NAME = "revoke-project-plugin:"
VERB_CONSENT = "lanes.project_plugin_consent"
VERB_REVOKE = "lanes.project_plugin_revoke"
REVOKED = "revoked"


def _plugin_harness(harness: str) -> None:
    """Only a plugin-style harness has a project plugin whose code could be consented."""
    h = harnessreg.get(harness)
    hk = getattr(h, "hooks", None)
    if hk is None or getattr(hk, "style", "") != "plugin":
        raise approval.ApprovalRefused(
            f"{harness} has no project hook plugin whose code could be consented"
        )


def canon(agent: str, harness: str, *, revoking: bool = False, data: str = "") -> Canon:
    """The exact person decision an agent may relay, bound to this harness and template digest."""
    _plugin_harness(harness)
    dig = digest()  # read once: the digest shown and the digest bound are the same value
    args: dict[str, Any] = {"harness": harness, "plugin_digest": dig}
    if not revoking:
        args.update(plugin_file=FILE_NAME, version=str(VERSION), preview=consent_diff(data))
    return Canon(
        verb=VERB_REVOKE if revoking else VERB_CONSENT,
        agent=agent,
        target=harness,
        args=args,
        state=REVOKED if revoking else dig,
    )


def _noted(harness: str, action: str, note: str) -> str:
    what = f"{action} project hook plugin {FILE_NAME} for {harness} at template digest {digest()}"
    return f"{what} -- {note.strip()}" if note.strip() else what


def _record(
    log: Any, harness: str, at: str, action: str, who: str, proxy: dict | None, note: str
) -> approval.Approval:
    """The one writer of a consent row: a person's grant at ``at`` (a digest or ``REVOKED``)."""
    _plugin_harness(harness)
    return approval.grant(
        log,
        consent_subject(harness),
        at,
        note=_noted(harness, action, note),
        requested_agent=who,
        proxy=proxy,
    )


def grant(
    log: Any, harness: str, *, requested_agent: str = "", proxy=None, note: str = ""
) -> approval.Approval:
    """A person consents to the current template; the proxy stamp relays their decision."""
    return _record(log, harness, digest(), "consent to", requested_agent, proxy, note)


def revoke(
    log: Any, harness: str, *, requested_agent: str = "", proxy=None, note: str = ""
) -> approval.Approval:
    """A person withdraws the consent; the latest grant decides at the next install."""
    return _record(log, harness, REVOKED, "revoke", requested_agent, proxy, note)


def missing_consent(harness: str, state: Any, data: str = "") -> str:
    """Why these plugin bytes are not approved, or "" when a PERSON approved this digest.

    ``approval.check`` owns digest matching (an earlier digest, an agent's row or none all
    fail), so a changed template needs approving again. A revocation is a later standing grant
    at ``REVOKED``: only a person grant of the CURRENT digest after it passes, so consenting to
    other bytes never resurrects consent to revoked ones on a rollback."""
    subject, dig = consent_subject(harness), digest()
    if state is not None:
        rows = [r for r in getattr(state, "approvals", {}).get(subject, []) if r.get("human")]
        at = dict.fromkeys((dig, REVOKED), -1)
        for position, row in enumerate(rows):
            if row.get("digest") in at:
                at[row["digest"]] = position
        if at[dig] > at[REVOKED] and approval.check(state, subject, dig).ok:
            return ""
    return (
        f"{harness} runs this plugin code in every session of the project. A person approves "
        f"this plugin template at digest {dig} with `ddflow lanes approve {GRANT_NAME}{harness}` "
        f"(an agent: add `--approval request`, the operator answers in chat), then re-run; an "
        f"agent never approves it. Consent may be withdrawn with "
        f"`ddflow lanes approve {REVOKE_NAME}{harness}`.\n" + consent_diff(data)
    )


def path_for(repo: Path, hooks_file: str) -> Path:
    """Where the plugin lives: the descriptor's plugin directory in the project."""
    p = Path(hooks_file)
    if not p.parts or p.is_absolute() or ".." in p.parts or any(c in hooks_file for c in "~$:\\"):
        raise ValueError(f"{hooks_file} is not a project directory ddflow writes")
    return Path(repo) / p / FILE_NAME


def _ours(path: Path) -> bool:
    try:
        return path.read_text(encoding="utf-8").splitlines()[0].startswith(MARKER)
    except (FileNotFoundError, IndexError, UnicodeDecodeError):
        return False


def installed(path: Path) -> bool | None:
    """True when our plugin is there, False when absent, None when a foreign file holds the name."""
    if not (path.exists() or path.is_symlink()):
        return False
    return True if _ours(path) and not path.is_symlink() else None


def install(path: Path, text: str) -> str:
    """Write (or refresh) the plugin. A file with our name that is not ours is never touched:
    a new file is created exclusively, so one that appears after the check is refused too."""
    state = installed(path)
    if state is None:
        raise FileExistsError(f"{path} exists and is not a ddflow plugin; not touching it")
    if not state:
        try:
            with recording(path, text):
                atomic_write(path, text, exclusive=True)
        except FileExistsError:
            if installed(path) is not True:  # a foreign file won the race: never touch it
                raise FileExistsError(
                    f"{path} appeared while installing and is not ours; not touching it"
                ) from None
            # a parallel install of ours won: fall through to refresh or accept it
        else:
            return f"added the ddflow project plugin {path}"
    if path.read_text(encoding="utf-8") == text:
        return f"the ddflow project plugin is already in {path}"
    side = _claim(path)
    if side is not None and not _judge(side, path):
        raise FileExistsError(f"{path} was replaced by a file that is not ours; not touching it")
    try:
        mode = stat.S_IMODE(side.stat().st_mode) if side is not None else None
        with recording(path, text):
            atomic_write(path, text, exclusive=True, mode=mode)
    except FileExistsError:
        if side is not None:
            side.unlink(missing_ok=True)  # ours, superseded; the newcomer is left alone
        raise FileExistsError(f"{path} appeared while updating; not touching it") from None
    except OSError as exc:  # the old plugin comes back; the write error stays the one reported
        if side is not None:
            _restore(side, path, exc)
        raise
    if side is not None:
        side.unlink(missing_ok=True)
    return f"updated the ddflow project plugin {path}"


def _claim(path: Path) -> Path | None:
    """Take the file by an atomic rename to a name of our own: whatever sits at ``path`` at that
    instant is now ours to judge, and no other writer can swap it between the check and the act.
    None when nothing was there."""
    side = path.with_name(f".{path.name}.claim-{PROC.current_pid()}-{ENT.DEFAULT.token_hex(4)}")
    try:
        replace_path(path, side)
    except FileNotFoundError:
        return None
    return side


def _ours_file(side: Path) -> bool:
    return _ours(side) and not side.is_symlink()


def _judge(side: Path, path: Path) -> bool:
    """Whether the claimed file is ours. A foreign one is given its name back before False; a
    failure of the check itself puts ours back too and is re-raised."""
    try:
        ours = _ours_file(side)
    except OSError as exc:
        _restore(side, path, exc)
        raise
    if not ours:
        _put_back(side, path)
    return ours


def _restore(side: Path, path: Path, exc: OSError) -> None:
    """Best effort after a failure: the claimed file gets its name back. If that fails too, the
    original error is raised, naming where the file is kept."""
    try:
        _put_back(side, path)
    except OSError as lost:
        raise OSError(f"{exc}; the previous file is kept at {side} ({lost})") from exc


def _put_back(side: Path, path: Path) -> None:
    """Give a claimed foreign file its name back, never replacing a newcomer: a hard link fails
    when the name is taken, and then the file is kept under its claim name and named."""
    try:
        FS.link_path(side, path)
    except FileExistsError:
        raise FileExistsError(
            f"{path} is taken again; the file that was there is kept at {side}"
        ) from None
    except OSError:  # no hard links here: an exclusive rename is not available either
        raise FileExistsError(f"the file that was at {path} is kept at {side}") from None
    side.unlink(missing_ok=True)


def uninstall(path: Path) -> str:
    """Remove only our file; an empty plugin directory ddflow made is left (never guessed)."""
    state = installed(path)
    if state is None:
        raise FileExistsError(f"{path} exists and is not a ddflow plugin; not removing it")
    if not state:
        return f"no ddflow project plugin at {path}; nothing to remove"
    side = _claim(path)
    if side is None:
        return f"no ddflow project plugin at {path}; nothing to remove"
    if not _judge(side, path):
        raise FileExistsError(f"{path} was replaced by a file that is not ours; not removing it")
    try:
        side.unlink(missing_ok=True)
    except OSError as exc:  # the removal failed: the plugin goes back where it was
        _restore(side, path, exc)
        raise
    return f"removed the ddflow project plugin {path}"
