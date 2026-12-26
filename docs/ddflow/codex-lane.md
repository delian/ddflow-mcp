# Supervised Codex lanes

A Codex lane is an ordinary spawned lane: `ddflow spawn --run --template <name> --item <id>`,
or the `codex-exec` lane backend (`docs/ddflow/lane-backend.md`), which takes codex templates
only. The agent is `codex exec --json` (checked on codex-cli 0.172.0), one turn, with a private
HOME and `CODEX_HOME` and the item's brief on stdin. A sandboxed lane also gets ddflow's MCP
server in that home's `config.toml`; a `full_access` lane is edit-only and gets none (below).

## The template

In the machine-local `.ddflow/local/lane-templates.toml`:

```toml
[template.codex-chatgpt]
harness = "codex"
family = "openai"
auth = "harness_login"
full_access = true                # leave out for Codex's workspace-write sandbox
budget_usd = 1.0
price_in = 0.0                    # a subscription login has no per-token price
price_out = 0.0
trust = 1
```

`model` is optional (left out, Codex uses its own default). `route` is only for an API-key lane.

## What a person does once

1. Name the login file, in the local layer (the knob is operator-only):
   `[lanes.auth]` with `codex = ["~/.codex/auth.json"]`.
2. Consent to the pass-through: `ddflow lanes approve auth:codex`.
3. Approve the template: `ddflow lanes approve codex-chatgpt`.

The login file is copied read-only (mode 0400) into the lane's `CODEX_HOME` and removed with the
lane. ddflow copies the bytes; it never prints or records them.

Not verified: what Codex does when it has to refresh the ChatGPT token inside a lane. The copy is
read-only, and a refresh that rotates the refresh token could log the operator's own session out.

## Full access means edit-only, confined by the operating system

`full_access = true` runs `codex exec --sandbox danger-full-access`: Codex's own sandbox is off
(it cannot start on this kind of host: `bwrap` is refused, and its Landlock mode needs `bwrap`).
ddflow therefore confines the whole lane process tree itself (operator, question Q3c753e978b,
option A), through the `Confinement` port (`adapters/confine.md`), before `codex` is started:

* **writes**: only the lane's temp folder, its home and its `CODEX_HOME`, and the entries that
  exist at the worktree's top level when it starts. No **hidden** top-level entry (the `.git`
  pointer, the committed `.ddflow/events`, `.claude`, `.codex`, `.github`, hook configuration: a
  trusted session runs or commits these next), nothing can be created or removed directly at the
  top level, and a top-level entry holding a file with a second hard link is read only (a package
  cache shares such files with other trees);
* **reads**: everything except the hidden entries of your home (`~/.ssh`, `~/.aws`, `~/.config`,
  `~/.codex`, ...; `~/.local/bin`, `~/.local/lib`, `~/.local/share/uv` and `~/.nix-profile` stay)
  and `/run/user`. The lane's own login copy in `CODEX_HOME` is readable;
* **network**: TCP connect to port 443, port 53 and the route's port only; no listening (`listen` itself is refused); no Unix
  socket by path or abstract name, no MPTCP, no TCP Fast Open, no io_uring, no System V or POSIX queues or shared memory, no
  `ptrace` or `process_vm_*`.

Standard input, output and error must be pipes or `/dev/null`; every other inherited
descriptor is closed.

A host that cannot apply all of it (not Linux x86_64, Landlock ABI below 4, seccomp refused)
refuses the launch with the reason. There is no unconfined fallback. A launch whose argv turns
the sandbox off without `full_access` is refused, and so is full access in
the headless runner `services/lanes/codex_exec.run`.

### What an edit-only lane does not do

It commits nothing and records nothing in ddflow: it has no ddflow MCP server and runs no gate.
It leaves its changes uncommitted and ends; a trusted session reviews the diff, commits and runs
the gates. The lane's lease is not renewed from inside (`[lease].ttl_s`), so take the item over
before committing.

### What fails inside the confinement

Seen in an offline run of codex-cli 0.172.0 (2026-12-24); the lane's instructions say the same:

* a command with `tty=true` (`openpty` is refused), so there is no `write_stdin` into a running
  shell;
* multiprocessing semaphores (no `/dev/shm`);
* Unix sockets;
* to list a parent directory of the worktree: a pytest whose rootdir is outside the worktree fails;
* to create anything at the worktree's top level (`.pytest_cache`, `.venv`).

### STILL POSSIBLE (the approval states these)

* `chmod`, `chown`, timestamps and extended attributes of your other files can still be changed;
* other processes' command lines stay readable (not their environment or memory);
* everything not hidden stays readable: the repository (with `.ddflow/local`), the non-hidden
  files of your home, `/tmp`, `/etc`;
* the network is open to any host on TCP 443, 53 and the route's port, and to UDP, this machine
  included (local services on those ports): the lane can send what it can read to the provider
  or elsewhere;
* it can signal (stop) your other processes;
* what it writes runs unconfined when the trusted session commits (commit hooks) and runs the
  tests and gates: **read the diff first**.

## Guards besides the confinement

* the item's claim in its own worktree and branch;
* a `PreToolUse` hook in the lane's `CODEX_HOME/hooks.json`: an early, readable refusal of
  `[hooks].forbidden_commands` and of `apply_patch` edits outside the lease. It is **not** the
  boundary: it runs inside the sandbox, the lane can edit it, and it allows a call when its own
  check crashes. Within the worktree, the lease is checked when the trusted session commits;
* without `full_access`: the git pre-commit lease check and the merge and complete gates;
* the supervisor's idle stop (`[lanes].run_idle_s`).

A lane's final message in `spawn status --result` is the last agent message of its turn. A lane
has no steering, resume, `max_turns`, `effort` or cost figure.

## Not verified

No real `codex` has been run under the confinement: the tests use a fake binary. Codex may need
something the policy refuses (a Unix socket, a file outside its home); it would then fail, not
escape.

## What was probed

Offline, codex-cli 0.172.0 against a canned endpoint on 127.0.0.1, no login, no model
(2026-12-23): the hook in `$CODEX_HOME/hooks.json` fires for shell commands (`tool_name` `Bash`,
`tool_input.command`) and for `apply_patch` (`tool_name` `apply_patch`, the patch text in
`tool_input.command`); exit 2 blocks the call. It runs only with
`--dangerously-bypass-hook-trust`; without that flag it is silently not run. A hook file inside
the untrusted worktree (`.codex/hooks.json`) did not run even with the flag.

A sandboxed lane's `config.toml` marks ddflow's server `required = true`. Without it Codex starts the first
turn while the server is still starting (about 2 s), and a search for its tools then finds none.
With it, the first `tool_search` returned the `mcp__ddflow` namespace (same probe setup, model
metadata of `gpt-5.5`, which defers MCP tools behind `tool_search`).

## Ports and adapters

One new port, `Confinement` (`adapters/confine.md`). The launch is the service layer: the child process and its stream go through the
`Lane` driver (`services/lane_headless`, over `infra.proc`), the linked-worktree check through
`adapters.git`, the login copies through `adapters/fsio_beneath`, the config file through
`services/lanes/home_config` (`adapters.toml`, `infra.fsio`), the consent through the `approval`
primitive, the confinement through `adapters/confine` (the policy is built by
`services/lanes/confine`). The `codex-exec` backend (`api/lane_backend_codex_exec.py`) only calls the spawn API.
