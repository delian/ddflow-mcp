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

- B2da8e409cc fixed (a lane must leave no service behind).
- The person's `"autoupdate": true`: 2.4.1 may move itself to a newer version; the operator
  chose 2.4.1. Lanes do not read that file (private HOME), but the binary is shared.
  The facts here say `ver = 2.4.1`; nothing yet reports a binary of another version
  (task OC-fact-version-drift-note).
- A project knob for the lane-private settings (OC-lane-settings-knob).
