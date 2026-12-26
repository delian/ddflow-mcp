# Security and hardening

What ddflow refuses on its own, so that text from a clone, an org layer or an imported pack cannot act with your rights. Part of the ddflow [README](../../README.md).

## Templates run in a sandbox

Prompts (`.ddflow/prompts/*.md`, `prompts/commands/`, `[[macro]]` bodies), the lane provider templates and every other text template render through the `Templates` port. That port builds a Jinja **immutable sandbox** (`ImmutableSandboxedEnvironment`) with the same settings as before (`StrictUndefined`, no autoescape for markdown), so:

- a private or dunder attribute is refused: `{{ ''.__class__.__mro__ }}`, `{{ cycler.__init__.__globals__ }}`, `{{ x['__class__'] }}`, `{{ x|attr('__class__') }}`;
- a template may **call** only what is on a short allow-list: the Jinja globals (`range`, `dict`, `cycler`, `joiner`, `namespace`), macros the template defines, `loop(...)`, `loop.cycle(...)`, `cycler.next()`, `super()`, and the built-in methods of plain values (`str`, `bytes`, numbers, `list`, `tuple`, `dict`, `set`, `date`/`datetime`/`timedelta`, `Decimal`), such as `'a b'.split()` or `d.items()`. A function or a method of an object the caller put in the render variables is **not** callable from a template;
- a list, dict or set cannot be changed from a template (`items.append(...)`, `d.update(...)`);
- `lipsum` is removed (it is backed by `random`; a prompt must render the same twice).

Filters and tests are ddflow's or Jinja's own and are not affected.

A refusal is a `TemplateError` (class `SandboxViolation`), never a traceback. It names the template, the line and the expression, and Jinja's reason, which names a type and never a variable's value:

```
template review_user line 3: refused by the template sandbox in `{{ x.__class__ }}`: access to attribute '__class__' of 'int' object is unsafe.
```

Over `ddflow prompts get`, MCP `prompts/get` and `ddflow review` that text is what you see. To fix such a template, call a filter instead of an attribute (`{{ x|string }}`, `{{ items|length }}`), or pass the computed value in the render variables.

### The fallback renderer

When Jinja2 is not installed the strict stdlib renderer is used. It understands plain names, `if` and `for`, and refuses a name with a segment that starts with `_`.

### Known limits

- The sandbox stops access to Python internals and calls to anything off the allow-list. It does **not** bound CPU or memory: `{{ 'a' * 100000000 }}` or a very large `range` still allocate. The document export engine has size ceilings of its own (`ddflow export`); prompts do not.
- A template file can still `{% include %}` or `{% import %}` another file from the loader's directory; the lane file templates load only from their own package directory, and string prompts have no loader.
- The caller's render variables are data the shipped code chose; a template can read their public attributes.

The earlier position that `.ddflow/prompts` is trusted code is superseded for rendering: a prompt file is now text with a bounded vocabulary, not a program. Hooks and scripts you commit remain code, and are as trusted as the repository.

## Settings an agent cannot change alone

An agent's config write needs the operator for **every setting that is not on a reviewed free list** (operator decision Q7dde2c396e; B17237b95aa, Bfe4af0c96a). Free are sizing, timing, wording, display and housekeeping (`ddflow/templates/config_guard/free.toml`). Not free: what a gate runs or how it is judged, any command ddflow runs (`ci.command`, `docs.lint_command`, `wake.command`, ...), a guard (`locks.mode`, `[enforce]`, `[hooks]` lists), a consent or redaction rule, where words, code or secrets go (`[notify]` endpoints, `log.checkpoint_push`, `flow.integration`), the operator's own switches (`dispatch.mode`, the kill files, `health.mode`, `[review].max_rounds` and `on_exceed`), and who counts as whom. A setting added later is protected until somebody puts it on the list. Of a `[gate.<id>]` table only `title`, `description` and `timeout_s` are free; a gate the edit adds may say anything but its `command`. Where a direction is known, tightening stays free: adding to `gates.required` or to a pipeline (taking any gate out needs the operator), a stricter `[enforce].commit_without_lease` or `[merge].when_main_red`, fewer `[hooks].allowed_commands`, `[approvals].accept_harness` off, `[agent].require_operator_token` on. An agent's environment is held to the same list, with a few exceptions named in `services/approvals/env_guard.py`. The operator is their own unmarked shell, or an agent spending an approval they answered (D-config-guard-operator-loosens-2026-12-01). No tool write at all clears a gate's `human` flag. The guard compares the parsed file before and after the write, so the spelling of the edit (a table value, an inline table, an appended block) makes no difference. The agent's route is `ddflow config KEY VALUE --approval request`, then the answered id. Over MCP it is the same: `ddflow_configure` with `approval="request"`, then with the id. Only the agent that asked may spend it, once, for that very change. 

**A direct edit of the files** (B710499fb50) is met in two places. The pre-tool hook refuses an agent's write to a config file in force (`.ddflow/config.toml`, `gates.toml`, and both under `.ddflow/local/`, of the primary checkout): a shell command that writes one, or removes or replaces a directory holding one, is refused as it stands, an edit tool's call only when its result would loosen a person-only setting. A lane's own copy and another project's files are free. What gets past the hook (`python -c`, a hook that is not installed, a merge) is in force at once and is then named by `ddflow doctor` and by the brief, so also at session start: ddflow keeps what the protected settings said when it last wrote them in `.ddflow/local/config-record.json` and compares. The operator settles a change from their own shell: the old value back, `ddflow config KEY VALUE` to keep one, or the record deleted to keep all. The record shows that a value changed outside ddflow. It does not show who changed it, vouches for nothing older than itself, and proves nothing against a process that rewrites the record too.

## The forbidden-command guard

`[hooks].forbidden_commands` (the process killers, `git push`, the recursive delete of the event log, `--force`, ...) is checked by the agent's Bash hook before a command runs. The guard targets an **agent's mistakes**, not an adversary: it is not a shell parser, and a person who wants to run a forbidden command can. It reads the ordinary shapes an agent writes as the commands they hold, so a forbidden command inside one is still refused:

- a brace group and the bodies of `if`/`elif`/`else`, `while`, `until`, `for`, a function (`f() { ...; }`, `function f { ...; }`), a `!` negation and a `time` keyword;
- the string given to `sh -c`, `bash -lc`, `sh -ec` (any option cluster holding `c`), and the arguments of `eval`;
- `find ... -exec CMD {} \;`, `-execdir`, `-ok`, `-okdir` (and the `+` form): `CMD` is a command, with `{}` standing for each start path;
- a script fed to a shell on stdin: `echo 'CMD' | sh`, `printf '%s\n' 'CMD' | bash -s`, `sh <<< 'CMD'`, and a here-document whose line names a shell (`bash <<EOF`, `cat <<EOF | sh`); `echo PATH | xargs CMD` runs `CMD PATH`;
- `$(...)`, backticks and backslash-newline continuations (as before);
- the wrappers `sudo`, `env`, `nohup`, `time`, `timeout`, `nice`, `setsid`, `ionice` and `stdbuf`.

The event log is guarded by its **path**, not by one spelling of `rm -rf`. `rm -r -f .ddflow`, `rm -fr`, `rm -Rf`, `rm --recursive --force .ddflow` and `rm -rf .ddflow/events` all read as the same recursive force delete. A data-aware guard also refuses `mv`, `unlink`, `shred` and `truncate` on a path under `.ddflow/`, a recursive `rm` of `.ddflow` or any `rm` of a shard in `.ddflow/events`, `find .ddflow ... -delete` or `-exec rm`, and `git clean` over it (`git clean -n` is allowed). Scratch under `.ddflow/local` is still removable with a plain `rm`. `DDFLOW_HOOKS_ALLOW=ddflow-dir` lifts this guard alone for a session; `all` lifts it with the rest.

**A discard that could lose uncommitted event lines is refused in the primary checkout** (Ba34619983b, B6f25cd0579). While a shard in `.ddflow/events` holds lines git has not committed, `git checkout`, `git restore`, a forced `git checkout -f` / `git switch -f` / `--discard-changes`, and `git clean` are judged by the paths they name. A `git checkout` or `git restore` whose every pathspec lies outside `.ddflow/events` passes: `git checkout -- README.md .ddflow/config.toml`, `git restore docs/a.md`, `git -C other/tree checkout -- tests/test_x.py`. Each pathspec is read where git runs (the shell's directory, a `cd` in the line, the `-C` chain), and the checkouts judged are the hook's own and those the line names: from a linked worktree, `git -C /primary restore .ddflow/events/x.jsonl` is the primary's loss and is refused. Still refused: no pathspec, `.`, a directory above the log, a path inside it, a glob or pathspec magic other than `:(top)`, `--pathspec-from-file`, a forced branch switch, and anything the guard cannot read (a variable, `~`, a brace list or extended glob, in the path or in a `cd`/`-C` before it; a bare `cd` or `cd -`; `xargs`; `--git-dir`, `--work-tree`, `GIT_DIR=`). `git clean` keeps the wider rule: nothing under `.ddflow`, no `-C`. The way past a refusal is to name the paths, or to commit the log first; a live session's own shard is written at every tool call, so from inside a session naming the paths is the route that works.

**Installs from a lane's worktree stay in that worktree** (B1e537cfe24). The primary checkout's shared `.venv` holds the editable install every agent's `ddflow` runs from. From a linked worktree, `uv pip install|sync|uninstall`, `pip install|uninstall` (and `python -m pip ...`) and `uv run|sync|add|remove --active` are refused when the environment they would write lies outside the worktree: the activated `VIRTUAL_ENV`, an interpreter path into the shared `.venv`, or, with nothing activated, the nearest `.venv` found walking up (the shared one when the tree has none). Writing it would repoint the shared install at the lane's tree, so the primary's `ddflow` imports another lane's code. Allowed: plain `uv run` / `uv sync` (the project's own `.venv`), the tree's environment named (`uv pip install --python .venv ...`, `.venv/bin/pip ...`, a `VIRTUAL_ENV` inside the tree), `--target` / `--prefix` / `--system`, reads (`pip list`), and anything in the primary checkout. `DDFLOW_HOOKS_ALLOW=shared-venv` lifts it. Limit: the hook sees the environment of the harness that runs it; a `VIRTUAL_ENV` set only inside the agent's shell is not visible to it, so a bare `uv pip install` there is judged by the nearest `.venv` (a claimed tree has its own, `isolate_venv`).

**When a check cannot run** (B-pretool-checks-fail-open), three of them refuse: with a config that cannot be read, the built-in `forbidden_commands` apply and the refusal says so; a checkout git cannot name counts as the primary for `@primary` entries; and `kill` with a literal pid is refused when the live gate runs cannot be looked up. Every other check lets the call through, because refusing there could stop every lane, and says `not checked` on stderr: hook input that is missing or not JSON, a discard or an install in a checkout git cannot name, a write whose lease could not be read. A directory outside any repository is an answer, not a failure.

A refusal names the command that matched, not the whole line. Look-alike data is not refused: a commit message that quotes a command, `echo 'cmd' | cat`, `echo hi | sh`, a here-document given to `cat`, `git rm -r --cached x`.

**A file write is judged by where the file lies** (B1704d29093), not by the folder the hook runs in, which for a harness's subagent is the folder of the session that started it. A path in a worktree is held to the live lease on that worktree. A caller known by name (`--agent`, `DDFLOW_AGENT`, or the name a subagent last claimed or renewed a lease with), or by the worktree it stands in, must hold that lease; any other is held to its globs, and the answer says that the session's callers cannot be told apart. `.ddflow/local/` is free for everyone but for the config files in it, and a file outside the project is not judged at all: no lease covers it, and the agent's own permission rules do (operator, Qc3ea33ae02). A caller named from outside (`DDFLOW_AGENT`, as ddflow names the lanes it launches, or `--agent` on the hook) is still held to its worktree. Which tools reach the check is the hook's `matcher`: one installed before ddflow judged writes names `Bash` alone, and `ddflow hooks status` and doctor then say what is not checked. A person's own `ddflow hooks install` adds the missing tools; an agent's leaves them and says so.

**A command handed to ddflow's own runners** is judged the same way (B61cda7a74a): `ddflow job run T -- CMD`, `ci run --command`, `bisect --cmd`, `perf run --cmd` and `lanes pty --cmd` refuse, for an agent and over MCP too, what its shell may not run, judged where the command would run. `DDFLOW_HOOKS_ALLOW` lifts nothing there; the operator's own shell is not judged. A bare `pytest` is refused in `job run` and `lanes pty`: the other three hold a suite slot, or measure or order tests.

**Known limits** (by design, there is no full parser): a command or script built at run time (`eval "$x"`, `sh script.sh`, `cat f | sh`), an interpreter's own string (`python -c`, `perl -e`, `awk system()`), and a path held in a variable (`D=.ddflow; rm -rf $D`). The path guard reads literal words only. It also reads a relative path from the hook's own directory and from every `cd` or `pushd` target on the line, whichever way the line runs, so `cd .ddflow && rm -rf .` is refused (and so, rarely, is a removal made after the line has left `.ddflow` again, or after a `cd` inside `sh -c` or `$( )`, which counts like any other). Past 64 directories the guard stops following them and refuses every removal or move of a relative path. A relative path to an ordinary file of a tree under `.ddflow/worktrees/` is not held against it; a path written with `.ddflow` in it is read as written. What the words do not say is not guessed: a symlinked directory, `CDPATH`, a target held in a variable, a bare `cd`, `cd -` and `popd` (the directory stack is the shell's) are not resolved. It does not see a glob (`.dd*`), a redirection that truncates a shard (`> .ddflow/events/x`), `cp /dev/null`, `rsync --delete` or a path an interpreter builds. Every here-document on a line that has a shell stage is scanned (which one the shell reads is not worth parsing), so a forbidden command written inside a here-document that another command on that line reads is refused too. To lift an entry for one session use `DDFLOW_HOOKS_ALLOW`, as before.

## Personal-data and payment-data scan

`ddflow scan` looks for personal data and payment data beside gitleaks, which finds credentials but has no rules for card numbers or personal data. It scans what the staged change adds (the default), what a range adds (`--range A..B`, or a bare base meaning `BASE..HEAD`), or named files, and the `ddflow_view` MCP family runs the same scan as its `scan` action (`diff` for the range, `kind` for detector groups).

The detectors are data, not code: `ddflow/templates/scan/pii_rules.toml` ships them and a project adds its own in `.ddflow/pii_rules.toml`. A project layer may add detectors and allow entries, switch a detector on or raise it from warn to block, and never loosen one. The card, IBAN and national-id detectors pair a pattern with a checksum, so a random number is not a finding; the contact detectors (emails, phones) are pattern-only, which is why they only warn:

| group | detectors | action |
|---|---|---|
| card | payment card numbers: the Luhn checksum and a known issuer range | block |
| iban | IBANs: the national length where known and the mod-97 check | block |
| national_id | US SSN (never-issued ranges excluded), Bulgaria EGN, Germany tax id, France INSEE, Spain DNI/NIE, Italy codice fiscale, Netherlands BSN, each with its checksum | block |
| contact | email addresses outside the reserved documentation domains, international phone numbers | warn |

Bare digit shapes that ordinary numbers would trip (the EGN, the German tax id, the BSN) also need a keyword on the same line (`context` in the rules file). The operator's answers that set these defaults are decision D-pd-commit-scan-answers-2026-11-27.

A finding prints the file, the line, the detector, its action and a mask (at most the first and last two characters). It never prints or records the matched value, nor its digest: beside the mask, a digest would let a reader guess the hidden digits of a short number. An `[[allow]]` entry names a `path` glob, or a `digest` of an exact value, with a `reason` and a `since` date. To allowlist a published test value by digest, compute it from standard input so the value stays out of your shell history: `python -c 'import sys; from ddflow.core.pii_detect import digest; print(digest(sys.stdin.read().strip()))'`. Remove real data instead of allowlisting it: a digest in a committed file can be guessed back for a short number. Exit codes: 0 clean or warnings only, 1 a blocking finding, 2 the scan could not run, which is never reported as clean. The report lists at most `[output].max_rows` findings (0: every one) and counts the rest. The MCP tool name `ddflow_scan` is in `[mcp].rare_tools`: the action costs no session-start schema of its own and stays callable.

### Ports and adapters

No new port. The staged change and a range are read with `git diff -U0` through the existing git port (`infra.worktree.git`), and named files are read in the api layer (`api/pii_scan.py`). The service (`services/pii_scan.py`) takes its text as an injected callable, which the tests replace with a fake, and the detectors (`core/pii_detect.py`) are pure functions over text. Nothing is written: the scan records no event, so no matched value can reach the event log.

### Limits

- Pattern and checksum based: it does not find person names or street addresses, which need a model. An optional local detector companion for those is planned, off by default and never installed without consent.
- It scans text one line at a time; a value split across lines is not found.
- Running it at commit, push and in the ci gate is a separate step (PD-commit-scan-surfaces).
