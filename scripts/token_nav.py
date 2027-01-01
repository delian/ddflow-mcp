"""How much of the agents' spend carries what they read to find their way around code (NAV-baseline);
the navigation part of token_report.py.

Code navigation (NAV-baseline): how much of the spend carries what an agent read to find its way around
code. Each call's price is laid on what its context holds: what is new since the last call at the price
of a cache write, the rest at what the call paid for the rest (mostly cache reads, and a write again after
a long wait). What was read stays in the context, and is paid for, until a compaction. A shell command is
navigation when every pipeline of it begins with a command that only looks at files. One that does other
things as well is `mixed`: left out of the low figure, whole in the high one, and in the estimate by the
part of its commands that look at code. How many bytes make a token is measured: what the context grew
by when one large result came in; with fewer than MIN_SAMPLES of those it is BYTES_PER_TOKEN."""

from __future__ import annotations

import json
import re
import shlex
from collections import defaultdict
from pathlib import Path

BYTES_PER_TOKEN = 4  # content size estimate, research s2
OTHER = "other"  # what is no navigation
# Navigation. Tools of the harness that look at files; commands that do; words that do nothing.
LOOK_TOOLS = ("Read", "Grep", "Glob", "LS", "NotebookRead", "LSP")
LOOK_COMMANDS = tuple(
    "cat head tail less more nl sed awk grep egrep fgrep zgrep rg ag ack ls find fd tree wc bat".split()
)
STDIN = tuple(
    "cat head tail less more nl sed awk grep egrep fgrep zgrep wc bat".split()
)  # without a file
LOOK_GIT = ("grep", "show", "ls-files", "ls-tree", "blame", "cat-file")
QUIET = tuple(
    "cd echo printf export set unset true false : test [ [[ pwd date wait read sleep break continue exit"
    " return local".split()
)
# What may follow in the pipe and still only shows what was read.
FILTERS = tuple(
    "head tail less more nl sed awk grep egrep fgrep rg sort uniq cut tr wc column tac paste fold cat jq".split()
)
GIT_OPTIONS = (
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
)  # before the subcommand, with a word of their own
TIMEOUT_OPTION = re.compile(r"-[a-z]*[sk]|--signal|--kill-after")
SHOWN = "$SHOWN"  # stands for what a `$(...)` printed
WRAPPERS = (
    "command",
    "env",
    "nohup",
    "nice",
    "stdbuf",
    "sudo",
    "exec",
    "builtin",
    "time",
)
LOOPS = tuple("for do done if then else elif fi while until { } ( ) !".split())
PATTERN_FIRST = ("grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack", "sed", "awk")
OUTPUT_PATH = re.compile(
    r"\.(?:output|log|jsonl|out)$|^/tmp/|/tasks/|\.ddflow/(?:local|events|runs|blobs)/"
)
DOCS_PATH = re.compile(r"\.(?:md|rst|txt|adoc)$|^docs/|/docs/")
CODE_PATH = re.compile(
    r"\.(?:py|pyi|js|jsx|ts|tsx|go|rs|c|h|cc|cpp|hpp|java|kt|rb|sh|bash|zsh|sql|toml|ya?ml|json|j2|html|css)$"
)
MIN_SAMPLES = 30  # results from which the size of a token is measured
SAMPLE_BYTES = 4_000  # a result at least this large, so that what comes with it does not matter
IMAGE_TOKENS = 1_500  # what a picture costs, about; its base64 letters are not read as text
NAV_KINDS = ("code", "docs", "output", "mixed")
ROLES = (  # of agents, by words in the name of their type
    ("explorer", r"research|explor"),
    ("implementer", r"implement|coder|fixer"),
    ("reviewer", r"review|critic"),
)


def _size(value) -> int:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return len(text.encode("utf-8", "replace"))


def _units(u: dict, w: dict) -> float:
    return sum(u[k] * w[k] for k in w)


class Look:
    """What a tool call looks at: ``kind`` ("" for no navigation), whether it is a ``whole`` file of
    code, a ``key`` that is equal for the same look at the same place, and which ``part`` of its
    commands looks at code."""

    def __init__(self, kind: str = "", whole: bool = False, key: str = "", part: float = 0.0):
        self.kind, self.whole, self.key = kind, whole, key
        self.part = part or float(kind == "code")


def _kind_of(paths) -> str:
    """The kind of what is read: code unless every path is output of a run, or else documentation."""
    kinds = [
        "output" if OUTPUT_PATH.search(p) else "docs" if DOCS_PATH.search(p) else "code"
        for p in paths
    ]
    return next((k for k in ("code", "docs", "output") if k in kinds), "code")


def _uncommented(line: str) -> str:
    for hit in re.finditer(r"(?:^|\s)#", line):
        before = line[: hit.start()]
        if not (before.count("'") % 2 or before.count('"') % 2):
            return before
    return line


def _tokens(command: str) -> list[str] | None:
    """The words of a shell command, its operators and line ends apart; None when a quote is open."""
    command = re.sub(
        r"(?<!<)<<-?\s*(['\"]?)([\w.-]+)\1(.*)\n(?:.*\n)*?\s*\2(?=\n|$)", r" \3", command
    )  # a text given to the command
    command = "\n".join(map(_uncommented, command.split("\n")))
    inner = 1
    while inner:  # what it prints goes to the shell, and to the agent only if that is echoed
        command, inner = re.subn(r"\$\([^()]*\)|`[^`]*`", SHOWN, command)
    lexer = shlex.shlex(command.replace("\\\n", " "), posix=True, punctuation_chars=";&|()<>\n")
    lexer.whitespace, lexer.commenters = " \t\r", ""
    lexer.whitespace_split = True  # only blanks and operators end a word, not `$` or `:`
    try:
        return list(lexer)
    except ValueError:
        return None


def _pipelines(words: list[str]) -> list[list[list]]:
    """Each pipeline as its commands, each as [words, is its output sent elsewhere, does it write beside
    it]. What is sent elsewhere the agent does not see; `2>err` writes, and it still sees the rest."""
    found: list[list[list]] = []
    pipe: list[list] = []
    command: list = [[], False, False]
    given: list[str] = []  # files that `<` gives to the command
    opened: list[int] = []  # the pipelines found when each `(` was met
    group = None  # the pipelines of the `(...)` that just ended: a redirection after it is theirs
    parts = (
        part for word in [*words, ";"]
        for part in (re.findall(r"[()]|[<>&]*[<>][<>&]*|[;&|\n]+", word)
                     if set(word) <= set(";&|()<>\n") else [word])
    )  # fmt: skip
    for part in parts:
        if not set(part) <= set(";&|()<>\n"):
            command[0].append(part)
            continue
        if set(part) & set("<>"):
            target = next(parts, "")
            error = bool(command[0]) and command[0][-1].isdigit() and ">" in part
            descriptor = command[0].pop() if error else "1"
            if part == "<":
                given.append(target)
            elif (
                ">" in part
                and target != "/dev/null"
                and not (part.endswith("&") and (target.isdigit() or target == "-"))
            ):
                hit = (
                    [c for p in found[group:] for c in p]
                    if group is not None and not command[0]
                    else [command]
                )
                for c in hit:
                    c[2 if descriptor != "1" else 1] = True
            continue
        if command[0] or given:
            command[0] += given
            pipe.append(command)
        command, given = [[], False, False], []
        if part not in ("|", "|&") and pipe:
            found.append(pipe)
            pipe = []
        group = None
        if part == "(":
            opened.append(len(found))
        elif part == ")" and opened:
            group = opened.pop()
    return found


def _plain(words: list[str]) -> list[str]:
    """``words`` without the shell words, the assignments and the wrappers before the command."""
    while words:
        if words[0] == "for":
            return []
        if words[0] == "timeout":
            words = words[1:]
            while words and words[0].startswith("-"):
                words = words[2 if TIMEOUT_OPTION.fullmatch(words[0]) else 1 :]
            words = words[1:]
        elif words[0] in (*LOOPS, *WRAPPERS) or re.match(r"\w+=", words[0]):
            words = words[1:]
        else:
            break
    return words


# Words with which a command that looks at files writes or runs something.
CHANGES = {
    "sed": re.compile(r"-[nErsuz]*i.*|--in-place.*|(?:.*[/\d;}])?\s*w\s+\S+|\d*e\b.*"),
    "find": re.compile(r"-(?:delete|exec\w*|ok\w*|fprint\w*|fls)"),
    "fd": re.compile(r"-[xX]|--exec.*"),
    "sort": re.compile(r"-\w*o.*|--output.*"),
    "git": re.compile(r"--output.*"),
}


def _changes(name: str, rest: list[str]) -> bool:
    """Whether a command that looks at files changes some, or runs something, with these words."""
    rule = CHANGES.get(name)
    return rule is not None and any(map(rule.fullmatch, rest[: [*rest, "--"].index("--")]))


def _paths(name: str, rest: list[str]) -> list[str]:
    """The files among the words of a command: no option, no number of one, and no pattern."""
    out: list[str] = []
    pattern = name in PATTERN_FIRST
    before = ""
    for n, word in enumerate(rest):
        if word == "--":
            out += rest[n + 1 :]
            break
        if name in PATTERN_FIRST and before in ("-e", "-f", "--regexp", "--expression", "--file"):
            pattern = False
        elif not word.startswith("-") and not (word.isdigit() and before.startswith("-")):
            out.append(word)
        before = word
    return out[1:] if pattern else out


def _one(pipe, held=frozenset()) -> Look | None:
    """What one pipeline looks at; None when it does nothing that shows. ``held``: variables that hold
    what a `$(...)` printed."""
    words = _plain(pipe[0][0])
    if not words:
        return None
    later = [[w[0].rsplit("/", 1)[-1], *w[1:]] if (w := _plain(c[0])) else [""] for c in pipe[1:]]
    hidden = any(c[1] for c in pipe)
    also = any(c[2] for c in pipe) or any(
        w[0] not in FILTERS or _changes(w[0], w[1:]) for w in later
    )
    name, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if name in QUIET:
        if (
            name in ("echo", "printf")
            and not hidden
            and any(SHOWN in w or held & set(re.findall(r"\w+", w)) for w in rest)
        ):
            return Look("mixed", part=0.5)  # it may show a file: who knows
        return Look() if hidden or also else None
    searched = name == "git"  # without a file it looks at the whole repository
    if searched:
        while rest and rest[0].startswith("-"):
            rest = rest[2 if rest[0] in GIT_OPTIONS else 1 :]
        if not rest or rest[0] not in LOOK_GIT or _changes(name, rest):
            return Look()
        name, rest = ("grep" if rest[0] == "grep" else name), rest[1:]
    elif name not in LOOK_COMMANDS:
        return Look()
    if hidden or _changes(name, rest):
        return Look()
    paths = _paths(name, rest)
    recursive = any(re.match(r"-\w*[rR]|--recursive", w) for w in rest)
    if not paths and name in STDIN and not (searched or recursive):
        return Look()  # it shows what it is given, and no file
    if also:
        return Look("mixed", part=0.5)
    whole = (
        name in ("cat", "bat") and not later and bool(paths) and all(map(CODE_PATH.search, paths))
    )
    return Look(_kind_of(paths), whole)


def look(name: str, given) -> Look:
    """What a tool call looks at (`Look`)."""
    given = given if isinstance(given, dict) else {}
    if name in LOOK_TOOLS:
        path = str(given.get("file_path") or given.get("path") or given.get("notebook_path") or "")
        whole = name == "Read" and not (given.get("offset") or given.get("limit"))
        key = json.dumps([name, given], sort_keys=True)
        return Look(_kind_of([path]), whole and bool(CODE_PATH.search(path)), key)
    if name != "Bash":
        return Look()
    command = str(given.get("command") or "")
    words = _tokens(command)
    if words is None:  # cannot be read: at most mixed
        known = any(re.search(rf"(?:^|[;&|\n(]\s*){c}\b", command) for c in LOOK_COMMANDS)
        return Look("mixed" if known else "")
    held = {m[1] for w in words if (m := re.match(r"(\w+)=.*" + re.escape(SHOWN), w))}
    found = [got for pipe in _pipelines(words) if (got := _one(pipe, held)) is not None]
    kinds = {got.kind for got in found}
    if not kinds - {""}:
        return Look()
    if kinds & {"", "mixed"}:
        return Look("mixed", part=sum(got.part for got in found) / len(found))
    kind = next(k for k in NAV_KINDS if k in kinds)
    return Look(kind, all(got.whole for got in found), command)


def _text_size(content) -> tuple[int, int]:
    """(bytes of text, pictures) of a tool result as the model reads it."""
    if not isinstance(content, list):
        return _size(content or ""), 0
    pictures = sum(isinstance(b, dict) and b.get("type") == "image" for b in content)
    texts = [b.get("text", "") if isinstance(b, dict) else str(b) for b in content]
    return sum(map(_size, texts)), pictures


def _nav_adds(entry, blocks, looks):
    """Yield (`Look`, bytes, pictures, is it the words of the call, digest of a result) for what an
    entry adds."""
    for b in blocks:
        if b.get("type") == "tool_use":
            got = looks[b.get("id")] = look(b.get("name", ""), b.get("input"))
            yield got, _size(b.get("input", "")), 0, True, 0
        elif b.get("type") == "tool_result":
            content = b.get("content", "")
            got = looks.get(b.get("tool_use_id"), Look())
            yield got, *_text_size(content), False, hash(str(content)) or 1
        else:
            thought = b.get("thinking")
            # a key tells apart what is no report of the agent: what it thought and what it was told
            got = Look(
                key="thought" if thought else "" if entry.get("type") == "assistant" else "told"
            )
            yield (
                got,
                _size(thought or b.get("text") or ""),
                int(b.get("type") == "image"),
                False,
                0,
            )


class Repeats:
    """Whether a look showed what the same look showed before: in this agent, in another one, or
    before the last compaction of this one. Only hashes are kept."""

    def __init__(self):
        self.before: set = set()  # of the agents read so far

    def agent(self, rows, resets):
        """Yield for each row the names of what it repeats."""
        mine: dict[tuple, int] = {}
        for got, _bytes, _pictures, words, digest, at in rows:
            if words or got.kind not in ("code", "docs") or not got.key:
                yield ()
                continue
            key = (hash(got.key), digest)
            if key in mine:
                lost = any(mine[key] <= cut <= at for cut in resets)
                yield ("same_agent", "after_compaction") if lost else ("same_agent",)
            else:
                yield ("other_agent",) if key in self.before else ()
            mine[key] = at
        self.before |= set(mine)


def _token_size(found) -> tuple[float, bool]:
    """(bytes per token, was it measured): over the calls that had one large result and nothing else
    new, its bytes by what the context grew beside the output of the call before."""
    size = grew = samples = 0
    for *_rest, res in found:
        came = defaultdict(list)
        for _look, bytes_, pictures, words, digest, at in res["nav"]:
            if not words:
                came[at].append(bytes_ if digest and not pictures else 0)
        context = [sum(c["usage"].values()) - c["usage"]["output"] for c in res["calls"]]
        for n in range(1, len(context)):
            more = context[n] - context[n - 1] - res["calls"][n - 1]["usage"]["output"]
            large = len(came[n]) == 1 and came[n][0] >= SAMPLE_BYTES
            if large and more > 0 and n not in res["resets"]:
                size, grew, samples = size + came[n][0], grew + more, samples + 1
    return (size / grew, True) if samples >= MIN_SAMPLES else (BYTES_PER_TOKEN, False)


def _charge(res, w, repeats, token_size) -> dict:
    """What a file's calls paid for each kind of navigation: {name: [tokens, units, reads]}, where a
    name is a kind, `whole` or one of `Repeats`. All prices of a call are laid on its context."""
    got: dict[str, list] = defaultdict(lambda: [0.0, 0.0, 0])
    due: dict[int, list] = defaultdict(list)
    marks = repeats.agent(res["nav"], res["resets"])
    for (row, size, pictures, words, _digest, at), again in zip(res["nav"], marks, strict=True):
        names = dict.fromkeys([row.kind or OTHER, *again], 1.0)
        if row.whole and not words:
            names["whole"] = 1.0
        if row.kind in ("code", "mixed"):
            names["estimate"] = row.part
        tokens = size / token_size + pictures * IMAGE_TOKENS
        due[at].append((names, tokens, words))
        if not words:
            for name, part in names.items():
                got[name][0] += tokens * part
                got[name][2] += 1
    held: dict[str, float] = defaultdict(float)  # tokens in the context, by name
    total = 0.0  # of the kinds alone: the other names lie over them
    for n, call in enumerate(res["calls"]):
        if n in res["resets"]:
            held.clear()
            total = 0.0
        u = call["usage"]
        wrote = u["input"] + u["write_5m"] + u["write_1h"]
        context = wrote + u["read"]
        if (
            not context
        ):  # a failed request: nothing was paid, and the next call reads what was added
            due[n + 1] = due[n] + due[n + 1]
            continue
        paid = _units(u, w) - u["output"] * w["output"]
        new = sum(tokens for _names, tokens, _words in due[n])
        fits = (
            min(1.0, context / (total + new)) if total + new else 1.0
        )  # an estimate over the truth
        fresh = min(new * fits, wrote)
        per_new = (paid - u["read"] * w["read"]) / wrote if wrote else w["read"]
        per_old = (paid - fresh * per_new) / (context - fresh) if context > fresh else 0.0
        for name, tokens in held.items():
            got[name][1] += tokens * fits * per_old
        part = fresh / (new * fits) if new else 0.0
        for names, tokens, _words in due[n]:
            price = tokens * fits * (part * per_new + (1 - part) * per_old)
            for name, weight in names.items():
                got[name][1] += price * weight
                held[name] += tokens * weight
            total += tokens
        # what this call wrote: the words of its tool calls, together never more than its output
        wrote_words = [(names, tokens) for names, tokens, words in due[n + 1] if words]
        said = sum(tokens for _names, tokens in wrote_words)
        for names, tokens in wrote_words:
            for name, weight in names.items():
                got[name][1] += (
                    tokens * (min(1.0, u["output"] / said) if said else 0.0) * w["output"] * weight
                )
    return got


def _agent_type(path: Path) -> str:
    """The role of an agent by the type on record; the type itself is a name and is not told."""
    try:
        kind = str(
            json.loads(path.with_suffix(".meta.json").read_text("utf-8")).get("agentType") or ""
        )
    except (OSError, ValueError, AttributeError):
        kind = ""
    return next(
        (role for role, words in ROLES if re.search(words, kind, re.I)),
        "other" if kind else "not recorded",
    )


def _report_size(res) -> int | None:
    """Bytes of what the agent said last, its report; None when it said nothing."""
    plain = (row for row in res["nav"] if not (row[0].kind or row[0].key or row[3] or row[4]))
    last = [row[1] for row in plain if row[1]]
    return last[-1] if last else None


def _nav_side(sums, units, status) -> dict:
    share = lambda v: v / units if units else None  # noqa: E731
    row = lambda name: {  # noqa: E731
        "reads": sums[name][2], "added": round(sums[name][0]), "units": sums[name][1],
        "share": share(sums[name][1]),
    }  # fmt: skip
    classes = {kind: row(kind) for kind in NAV_KINDS}
    classes["code"]["whole"] = row("whole")
    out = {
        "status": status,
        "units": units,
        "classes": classes,
        "share": classes["code"]["share"],
    }
    out["share_estimate"] = share(sums["estimate"][1])
    out["share_with_mixed"] = share(sums["code"][1] + sums["mixed"][1])
    return out


def _navigation(files, rep, w, harnesses) -> dict:
    """The navigation part of the report. ``files``: (side, path, analysed) of every readable one."""
    total = lambda: defaultdict(lambda: [0.0, 0.0, 0])  # noqa: E731
    sums = {"lead": total(), "subagents": total(), "all": total()}
    types: dict[str, dict] = {}
    start = lambda f: str(next((c["first"] for c in f[2]["calls"] if c["first"]), ""))  # noqa: E731
    repeats = Repeats()
    token_size, measured = _token_size(files)
    for side, path, res in sorted(
        files, key=start
    ):  # in time, so that a repeat comes after the first
        mine = _charge(res, w, repeats, token_size)
        for name, values in mine.items():
            for into in (sums[side], sums["all"]):
                into[name] = [a + b for a, b in zip(into[name], values, strict=True)]
        if side == "subagents" and res["calls"]:
            t = types.setdefault(
                _agent_type(path),
                {
                    "agents": 0,
                    "units": 0.0,
                    "code_units": 0.0,
                    "estimate": 0.0,
                    "reports": [],
                },
            )
            t["agents"] += 1
            t["units"] += sum(_units(c["usage"], w) for c in res["calls"])
            t["code_units"] += mine["code"][1]
            t["estimate"] += mine["estimate"][1]
            if (said := _report_size(res)) is not None:
                t["reports"].append(said / token_size)
    for t in types.values():
        t["share"] = t["code_units"] / t["units"] if t["units"] else None
        t["share_estimate"] = t["estimate"] / t["units"] if t["units"] else None
        reports = t.pop("reports")
        t["report_tokens"] = round(sum(reports) / len(reports)) if reports else None
    out = {}
    for side, count in (("lead", "files"), ("subagents", "agents")):
        none = not rep[side][count]
        out[side] = _nav_side(
            sums[side],
            rep[side]["units"],
            "UNAVAILABLE" if none else rep[side]["status"],
        )
    units = rep["lead"]["units"] + rep["subagents"]["units"]
    # of a side whose files could all not be read nothing is known, and so nothing of the whole
    known = not any(rep[side]["status"] == "UNAVAILABLE" for side in ("lead", "subagents"))
    every = _nav_side(sums["all"], units if known else 0, "")
    out |= {k: v for k, v in every.items() if k not in ("status", "units")}
    # a side without transcripts may be a side without agents; one that could not be read is a gap
    read = rep["lead"]["files"] + rep["subagents"]["agents"]
    out["status"] = "UNAVAILABLE" if not read else "PARTIAL" if rep["unavailable"] else "OK"
    out["repeats"] = {
        name: {"reads": sums["all"][name][2], "added": round(sums["all"][name][0]),
               "units": sums["all"][name][1], "share": sums["all"][name][1] / units if units else None}
        for name in ("same_agent", "after_compaction", "other_agent")
    }  # fmt: skip
    out["agent_types"] = types
    out |= {"bytes_per_token": round(token_size, 3), "measured": measured}
    # This reader knows one format: another harness is said to be unread, whatever lies there.
    out["harnesses"] = dict.fromkeys(harnesses or {}, "UNAVAILABLE")
    return out


def _pct(share) -> str:
    return "UNAVAILABLE" if share is None else f"{share:.1%}"


def _render_navigation(nav: dict) -> list[str]:
    said = lambda a: (  # noqa: E731
        f"code {_pct(a['share'])}, estimate {_pct(a['share_estimate'])}, with all mixed"
        f" {_pct(a['share_with_mixed'])} of the units"
    )
    L = [f"navigation: {nav['status']} {said(nav)}"]
    L += [
        f"  {side:10} {nav[side]['status']:11} {said(nav[side])}" for side in ("lead", "subagents")
    ]
    rows = [(k, nav["classes"][k]) for k in NAV_KINDS] + [
        ("whole code", nav["classes"]["code"]["whole"])
    ]
    rows += [(f"again: {k}", v) for k, v in nav["repeats"].items()]
    for name, d in rows:
        L.append(
            f"  {name:24} reads {d['reads']:>7,} added {d['added']:>12,} units {d['units']:>13,.0f}"
            f" share {_pct(d['share'])}"
        )
    for name, t in sorted(nav["agent_types"].items(), key=lambda kv: -kv[1]["units"]):
        size = t["report_tokens"]
        said = f", report {size:,} tokens on average" if size is not None else ""
        L.append(
            f"  agents of type {name}: {t['agents']}, code {_pct(t['share'])} of their units{said}"
        )
    how = "measured" if nav["measured"] else "assumed: too few large results to measure"
    L.append(f"  bytes per token: {nav['bytes_per_token']:.2f} ({how})")
    L += [f"  harness {name}: {status}" for name, status in nav["harnesses"].items()]
    return L
