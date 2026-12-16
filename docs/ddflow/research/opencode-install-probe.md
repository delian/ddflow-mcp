# opencode install and offline probe (OC-install-probe, 2026-12-16)

Consent: operator answer to Q65624b1134 ("Start the prep lane now, and I agree to installing
opencode for the trials"), decision D-opencode-install-consent-2026-12-16. Version: operator
answer to Qa9feadafc3 ("2.4.1 (the same version as your newest copy in /nix/store)").

## What was installed

- opencode 2.4.1, the CLI only, for one user, no sudo, no package manager.
- Source: the publisher's release `v2.4.1` of `github.com/anomalyco/opencode` (the repository
  the `opencode.ai/install` script downloads from; read, not run). Published 2026-11-23, not a
  prerelease.
- Asset `opencode-linux-x64.tar.gz`, 130647866 bytes, one member `opencode`.
- SHA-256 `9ddd18e3faf64eaeccf6a0fcbc96a5c7a14520ae5fd5b61e5be51d894f478b47`: equal in the
  release's `SHA256SUMS` file, in the GitHub release API `digest` of the asset, and in the
  downloaded file (`sha256sum -c`: OK), checked before the archive was extracted.
- Binary SHA-256 `ec93043f18f8a6b4d8e71ec9260e292ba6f91b66b142782135d40f0b58b0c152`.

Commands, in order:

    curl -fsS -L -o opencode-linux-x64.tar.gz https://github.com/anomalyco/opencode/releases/download/v2.4.1/opencode-linux-x64.tar.gz
    curl -fsS -L -o SHA256SUMS https://github.com/anomalyco/opencode/releases/download/v2.4.1/SHA256SUMS
    grep 'opencode-linux-x64.tar.gz$' SHA256SUMS | sha256sum -c -
    tar -xzf opencode-linux-x64.tar.gz -C <empty dir> --no-same-owner opencode
    install -m 0755 <empty dir>/opencode ~/.local/bin/opencode

`~/.local/bin` is the directory the lane's binary search already reads after PATH. Before the
first run, `"share": "disabled"` was added to the user's own `~/.config/opencode/opencode.json`
(a backup of the file was kept beside it); nothing else in that file was changed. It still
holds `"autoupdate": true`, the person's own setting: see open points.

## What was read (scratch HOME and XDG dirs, no model, no endpoint, no key)

| Probe | Result |
|---|---|
| `opencode --version` | `opencode v2.4.1` |
| `opencode run --help` | `--model, -m` (provider/model#variant), `--format` (default, json), `--file, -f`, `--auto`, `--session, -s`, `--continue`, `--fork`, `--worktree`, `--agent`, `--title`, `--archived`, `--thinking`; global `--standalone`, `--server`; no `--dir`, no `--variant` |
| `opencode --standalone debug config` on the lane-private file ddflow renders | accepted, exit 0; shown migrated: `providers.<id>.settings.baseURL`, `models.<id>.capabilities.tools`, model as `providerID`/`model`, `share: disabled`, `mcp.servers.ddflow` with the one `timeout` as `startup`, `catalog` and `execution`, `instructions` as given |
| log of that run | the `ddflow` MCP server was started; files in `.config/opencode/plugin/` and `plugins/` were found (`loading plugin`); the probe's stub plugin did not load (it was not a real plugin) |
| `opencode mcp list`, `opencode plugin list` | print none for the same home: they are not a way to check a lane's doors |

## Findings

1. Background service (bug B2da8e409cc, high). `opencode debug config` without `--standalone`
   started a detached `opencode serve --service` for the HOME it ran under, listening on
   127.0.0.1, which outlived the command. With `--standalone` none was started. ddflow's launch
   passes no `--standalone`; opencode 1.x has no such flag. The probe's own service was left
   running under the scratch HOME (this lane kills no process): it is stopped with
   `opencode service stop` run under that HOME.
2. The MCP timeout: `debug config` shows the one `timeout` value migrated into startup,
   catalog and execution settings on 2.4.1. That is the configuration only: no tool call was
   made, so that a call is ended at that time stays unverified (as the descriptor's
   `tool_timeout_note` says) until a call is seen cut at the limit or the 2.4.1 call path is read.
3. Two release lines exist: the `opencode.ai/install` script installs the newest 1.x by
   default; GitHub's latest is 2.5.1. ddflow's descriptor is written for 2.x.

## Not read

- Any run against a model: the `run --format json` stream of opencode 2.x, tool calls on the
  route, the lane plugin blocking a tool, the `question` tool in a non-interactive run.
- Whether `opencode run` (not only `debug config`) starts the service, and how
  `run --standalone` behaves.
- The MCP client name opencode 2.4.1 sends at `initialize`.

## Open points before a first trial

- B2da8e409cc fixed (a lane must leave no service behind): done, see the last section.
- The person's `"autoupdate": true`: 2.4.1 may move itself to a newer version; the operator
  chose 2.4.1. Lanes do not read that file (private HOME), but the binary is shared.
  The facts here say `ver = 2.4.1`; nothing yet reports a binary of another version
  (task OC-fact-version-drift-note).
- A project knob for the lane-private settings (OC-lane-settings-knob).

## The background service: why it exists and how a lane ends cleanly (fix-B2da8e409cc, 2026-12-16)

Operator question (verbatim): "investigate why opencode leaves a background process, should there
be a command sent (aka /exit) to finish cleanly and per convention the opencode work?"

Read on the installed 2.4.1 binary (help text, scratch HOME, `--standalone`, no model), in the
publisher's documentation (opencode.ai/docs/cli and /docs/troubleshooting) and in the source at
tag v2.4.1 (`packages/cli/src`, `packages/client/src`). No run against a model was made, so what
is marked "source" below was read, not observed.

| Question | Answer | Read where |
|---|---|---|
| What is the service for | opencode 2.x is a client and a server: one shared background server per user account (per HOME) owns sessions, configuration, plugins, permissions and tool execution, and every local client connects to it | docs, "Background service" |
| What starts it | Any command that resolves its server with autostart on: the interactive client, `opencode api`, `opencode debug config` (the probe's case) | docs; source `services/server-connection.ts`, `handlers/debug/config.ts` |
| Does `opencode run` start it | No (source): `run` resolves with autostart off, "uses the background service when it is already up, but never leaves a new one running". With no service registered it starts a private `serve --stdio` child that ends when the run's pipe closes | source `handlers/run.ts`, `services/standalone.ts` |
| How long it lives | Until it is stopped: `service stop`, a service setting change, `uninstall`, or a replacement by a client of another version. No idle timeout exists in the server process | source `server-process.ts`; docs name none |
| Its files | registration `~/.local/state/opencode/service.json`, settings `~/.config/opencode/service.json`; it keeps the state directory it was started with and does not inherit the caller's environment (variables are set with `service set env`) | docs, troubleshooting; source `service-config.ts` |

opencode's own ways to end work, and which apply to a headless lane:

| Convention | Applies to a lane |
|---|---|
| `/exit` in the interactive client | No: a lane is `opencode run`, which has no prompt to type into. It also only closes that client; the background service keeps running by design |
| The end of `opencode run` | Yes, and it is the clean end of the run: SIGINT or SIGTERM cancels the session and its jobs before the process and its private server stop (source `handlers/run.ts`). It does not stop a background service the run was attached to |
| `--standalone` | Yes: the run gets a private server that ends with it, and never attaches to a service registered under the HOME. Listed by `run --help` on 2.4.1; absent on 1.x |
| `opencode service set disabled true` | Possible, not used: the persisted form of `--standalone` for one HOME (it also stops a running service). It needs a write into the lane home before the launch and exists only on 2.x; the flag says the same per run |
| `opencode service stop` | Yes, at the end: opencode's own command for a service that is registered. It is a signal underneath (SIGTERM, then SIGKILL after about 5 s, to the pid in the registration file) |

What ddflow does (both, as descriptor data any harness can declare):

1. `[headless] standalone_flag = "--standalone"`, `standalone_since = "2"`: the lane's run has a
   private server. This is the main fix even though `run` starts no service by itself: without it
   a run attaches to any service registered under the lane HOME (one a tool call of the agent
   started, or one left by an earlier run in a resumed lane), and that server does not have the
   key variables ddflow hands the lane process.
2. `[headless] lane_end_argv = ["opencode", "service", "stop"]`, `lane_end_since = "2"`,
   `lane_end_when = ".local/state/opencode/service.json"`: at cleanup the agent's own stop runs
   under the lane HOME, only when the lane home holds a registration. It ends a service the
   agent started inside the lane. ddflow sends no signal itself. Because the stop signals the
   pid the registration names, `lane_end_pid_key = "pid"` makes ddflow check that process
   first: it must be alive and live in the lane home (its HOME or working directory); a
   stale registration whose number another process took is left alone and reported. Where
   there is no procfs (macOS) the working directory is read with `lsof` and the environment
   is not read; a process whose place cannot be read is not the lane's, so nothing is
   stopped and that is reported. What could not be ended is a structured part of the
   cleanup report, written to the lane's final detail and the supervisor's log.

Kilo 7.8.40 (`kilo --help`, `kilo run --help`): no `--standalone`, no `service` command, no
background service; `kilo serve` is a foreground server a person starts. Its descriptor declares
neither key and its lane launches as before.

Limits: the end command reads the shipped descriptor (cleanup is given the lane home only, and a
command taken from a file in that home would be the lane's to rewrite). The generic lane of the
other harnesses (`lane_driver.spec_from_headless`, `lanes/prepare.cleanup`) does not read the two
keys yet (task DX-generic-lane-agent-service). A daemon started by a gate TOOL inside a lane
(bug B7cd792996f, roborev) is the same class: a declared end command per tool would fit the same
cleanup step, with a scan for processes under an ended lane home as the backstop for what
declares nothing.

Self-update: the updater reads `autoupdate` from the global config of the HOME it runs under
(`true` installs, `"notify"` and the default only report, `false` or the variable
`OPENCODE_DISABLE_AUTOUPDATE=1` skip the check; source `services/updater.ts`). A lane has a
private HOME whose config ddflow writes without that key, so a lane does not install an update
(source, not observed). The person's own config has `"autoupdate": true`: their own interactive
sessions can replace the shared binary. ddflow reads the version at every launch and the two
keys above are conditional on it; a note when the version differs from the one the facts were
read on is task OC-fact-version-drift-note. Operator decision (answer to Q1dca95bf9f,
2026-12-16): "Detect only: lanes run whatever version is installed, ddflow reports when it
differs from the version its facts were read on (task OC-fact-version-drift-note); nothing is
pinned". So ddflow writes no `autoupdate` key into a lane's config and refuses no version.
