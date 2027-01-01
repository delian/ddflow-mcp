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
GREPS = ("grep", "egrep", "fgrep", "zgrep")
PATTERN_FIRST = (*GREPS, "rg", "ag", "ack", "sed", "awk")
OUTPUT_PATH = re.compile(
    r"\.(?:output|log|jsonl|out)$|(?:^|/)tmp/|/tasks/|\.ddflow/(?:local|events|runs|blobs)/"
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


OPERATOR = re.compile(r"&>>?|<<<|<>|[<>]{1,2}[&|]?|\|[|&]?|&&?|;+|[()\n]")


def _words(command: str) -> list[tuple[str, str]] | None:
    """A shell command as ("word", text), ("op", text) and ("to", descriptor and arrow); a comment is
    left out. What was quoted is a word, whatever it holds. None when a quote is open."""
    out: list[tuple[str, str]] = []
    word: str | None = None
    quoted = False
    n = 0

    def end():
        nonlocal word, quoted
        if word is not None:
            out.append(("word", word))
        word, quoted = None, False

    while n < len(command):
        c = command[n]
        if c == "\\":
            word = word if command[n + 1 : n + 2] == "\n" else (word or "") + command[n + 1 : n + 2]
            n += 2
        elif c in "'\"":
            close = re.compile(r"[^']*'" if c == "'" else r'(?:[^"\\]|\\.)*"', re.S).match(
                command, n + 1
            )
            if close is None:
                return None
            word, quoted, n = (word or "") + close[0][:-1], True, close.end()
        elif c == "#" and word is None:
            n = (command + "\n").index("\n", n)
        elif hit := OPERATOR.match(command, n):
            descriptor = ""
            if set(hit[0]) & set("<>"):
                if word is not None and word.isdigit() and not quoted:
                    descriptor, word = word, None
                end()
                out.append(("to", descriptor + hit[0]))
            else:
                end()
                out.append(("op", hit[0]))
            n = hit.end()
        elif c in " \t\r":
            end()
            n += 1
        else:
            word, n = (word or "") + c, n + 1
    end()
    return out


def _bare(command: str) -> str:
    """``command`` without the texts it gives to its commands, and with SHOWN for what a `$(...)`
    prints: that goes to the shell, and to the agent only if it is echoed."""
    command = re.sub(
        r"(?<!<)<<-?\s*(['\"]?)([\w.-]+)\1(.*)\n(?:.*\n)*?\s*\2(?=\n|$)", r" \3", command
    )
    inner = 1
    while inner:
        command, inner = re.subn(r"\$\([^()]*\)|`[^`]*`", SHOWN, command)
    return command


class Command:
    """One command of a pipeline: its words; whether its output goes elsewhere, so that the agent does
    not see it; whether it writes something beside that; whether it `opens` a file by `<>`, which makes
    one that is not there."""

    def __init__(self):
        self.words: list[str] = []
        self.hidden = self.writes = self.opens = False

    def send(self, arrow: str, target: str) -> None:
        """A redirection of it, such as `2>`."""
        descriptor = arrow.rstrip("<>&|") if arrow[0].isdigit() else ""
        twin = arrow.endswith("&") and target.isdigit()  # `2>&1`
        self.opens |= arrow.lstrip("0") == "<>"
        if ">" not in arrow or twin or arrow.lstrip("0") == "<>":
            return
        if descriptor in ("", "1"):
            self.hidden = True
        closed = arrow.endswith("&") and target == "-"
        self.writes |= target != "/dev/null" and not closed


def _pipelines(parts: list[tuple[str, str]]) -> list[list[Command]]:
    """The pipelines of a command. One that goes into a `(...)` is taken as one with it."""
    found: list[list[Command]] = []
    pipe: list[Command] = []
    now = Command()
    given: list[str] = []  # files that `<` gives to the command
    opened: list[int] = []  # the pipelines found when each `(` was met
    group = None  # where the `(...)` that just ended begins: a redirection after it is of all of it
    rest = iter([*parts, ("op", ";")])
    for kind, text in rest:
        if kind == "word":
            now.words.append(text)
        elif kind == "to":
            target = next(rest, ("", ""))[1]
            if text.lstrip("0") in ("<", "<>"):
                given.append(target)
            ended = [] if group is None or now.words else [c for p in found[group:] for c in p]
            for one in ended or [now]:
                one.send(text, target)
        else:
            if text == "(":
                opened.append(len(found))
                continue
            if now.words or given or now.hidden:
                now.words += given
                pipe.append(now)
            now, given, group = Command(), [], None
            if text not in ("|", "|&") and pipe:
                found.append(pipe)
                pipe = []
            if text == ")" and opened:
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


# Options by which a command that looks at files does something else, and shows nothing.
CHANGES = {
    "sed": re.compile(r"-[a-zA-Z]*i.*|--in-place.*"),
    "find": re.compile(r"-(?:delete|exec\w*|ok\w*|fprint\w*|fls)"),
    "fd": re.compile(r"-[xX]|--exec.*"),
    "sort": re.compile(r"-\w*o.*|--output.*"),
    "git": re.compile(r"--output.*"),
}
# A script of sed: the addresses before a command, and the two parts of `s/a/b/` with its flags.
SED_ADDRESS = re.compile(
    r"(?:[\s;{}!,+~$\d]|/(?:\\.|[^/\\])*/[IM]*|\\(.)(?:\\.|(?!\1)[^\\])*\1[IM]*)*", re.S
)
SED_PARTS = re.compile(r"(.)(?:\\.|(?!\1)[^\\])*\1(?:\\.|(?!\1)[^\\])*\1(\w*)", re.S)
SED_TEXT = {**dict.fromkeys("aic", r"(?:\\.|[^\\\n])*"), **dict.fromkeys("#rR", r"[^\n]*")}
SED_TEXT |= dict.fromkeys("bTt:", r"[^\n;}]*")
# Options with a word of their own, by command; the first group names a pattern or a script.
SCRIPTS = ("-e", "-f", "--regexp", "--expression", "--file")
# `-nefoo`: flags that take no word, then -e with its word
CLUSTERED = re.compile(r"-[EFGHILPRTUZabchilnoqrsuvwxyz]+e(.+)", re.S)
WITH_WORD = {
    **dict.fromkeys(("head", "tail"), ("-n", "-c", "--lines", "--bytes")),
    **dict.fromkeys(
        ("grep", "egrep", "fgrep", "zgrep", "rg", "ag", "ack"),
        ("-A", "-B", "-C", "-m", "-g", "-t", "--glob", "--type", "--max-count"),
    ),
    "sed": ("-l",), "awk": ("-F", "-v"), "find": ("-name", "-path", "-type", "-maxdepth", "-mindepth"),
}  # fmt: skip


def _split(name: str, rest: list[str]) -> tuple[list[str], list[str], list[str]]:
    """The words after a command as (options, scripts or patterns, files)."""
    options, scripts, files = [], [], []
    words = iter(rest)
    for word in words:
        if word == "--":
            files += words
        elif not word.startswith("-") or word == "-":
            files.append(word)
        else:
            options.append(word)
            if name in PATTERN_FIRST and word in SCRIPTS:
                given = next(words, "")  # of a file with a script only the name is known
                scripts.append("" if word in ("-f", "--file") else given)
            elif name in (*GREPS, "sed") and (clustered := CLUSTERED.fullmatch(word)):
                scripts.append(clustered[1])
            elif name in PATTERN_FIRST and re.match(r"-e.|--(?:regexp|expression|file)=", word):
                long, _, given = word.partition("=") if word[1] == "-" else ("", "", word[2:])
                scripts.append("" if long == "--file" else given)
            elif word in WITH_WORD.get(name, ()):
                next(words, None)
    if name in PATTERN_FIRST and not scripts and files:
        scripts.append(files.pop(0))
    return options, scripts, files


def _changes(name: str, options: list[str]) -> bool:
    rule = CHANGES.get(name)
    return rule is not None and any(map(rule.fullmatch, options))


def _sed_acts(script: str) -> bool:
    """Whether a script of sed writes a file or runs a command, by its `w`, `W` and `e`."""
    script = re.sub(r"\$\{\w+\}|\$\w{2,}", "1", script)  # a variable of the shell: a line number
    n = 0
    while (n := SED_ADDRESS.match(script, n).end()) < len(script):
        c, n = script[n], n + 1
        if c in "wWe":
            return True
        if c in "sy":
            parts = SED_PARTS.match(script, n)
            if parts is None or (c == "s" and set(parts[2]) & set("we")):
                return parts is not None
            n = parts.end()
        elif c in SED_TEXT:
            n = re.compile(SED_TEXT[c], re.S).match(script, n).end()
    return False


def _filters(words: list[str]) -> bool:
    """Whether a later command of a pipe only passes on what it is given."""
    name = words[0].rsplit("/", 1)[-1] if words else ""
    options, scripts, _files = _split(name, words[1:])
    writes = name == "sed" and any(map(_sed_acts, scripts))
    return name in FILTERS and not _changes(name, options) and not writes


def _beside(pipe: list[Command]) -> bool:
    """Whether a pipeline does something beside showing what its first command reads."""
    later = pipe[1:]
    acts = any(c.writes for c in pipe) or any(c.opens for c in later)
    return acts or not all(_filters(_plain(c.words)) for c in later)


def _quiet(name: str, rest: list[str], held: set[str], hidden: bool, also: bool) -> Look | None:
    """What a command looks at that reads no file itself, such as `echo`."""
    names = {n for w in rest for n in re.findall(r"\$\{?(\w+)", w)}
    if name in ("echo", "printf") and not hidden and names & (held | {SHOWN[1:]}):
        return Look("mixed", part=0.5)  # it may show a file: who knows
    return Look() if also else None


def _one(pipe: list[Command], held: set[str]) -> Look | None:
    """What one pipeline looks at; None when it does nothing that shows. ``held``: the variables that
    hold what a `$(...)` printed."""
    words = _plain(pipe[0].words)
    hidden = any(c.hidden for c in pipe)
    also = _beside(pipe)
    name, rest = (words[0].rsplit("/", 1)[-1], words[1:]) if words else ("", [])
    if not words or name in QUIET:
        return _quiet(name, rest, held, hidden, also or pipe[0].opens)
    searched = name == "git"  # without a file it looks at the whole repository
    if searched:
        while rest and rest[0].startswith("-"):
            rest = rest[2 if rest[0] in GIT_OPTIONS else 1 :]
        if not rest or rest[0] not in LOOK_GIT or _changes(name, rest):
            return Look()
        name, rest = ("grep" if rest[0] == "grep" else name), rest[1:]
    elif name not in LOOK_COMMANDS:
        return Look()
    options, scripts, files = _split(name, rest)
    if hidden or _changes(name, options):
        return Look()
    recursive = any(re.match(r"-\w*[rR]|--recursive", o) for o in options)
    if not files and name in STDIN and not (searched or recursive):
        return Look()  # it shows what it is given, and no file
    also |= pipe[0].opens and (len(files) > 1 or name not in STDIN)  # it shows others
    if also or (name == "sed" and any(map(_sed_acts, scripts))):
        return Look("mixed", part=0.5)
    whole = name in ("cat", "bat") and len(pipe) == 1 and all(map(CODE_PATH.search, files))
    return Look(_kind_of(files), whole)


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
    words = _words(_bare(command))
    if words is None:  # cannot be read: at most mixed
        known = any(re.search(rf"(?:^|[;&|\n(]\s*){c}\b", command) for c in LOOK_COMMANDS)
        return Look("mixed" if known else "")
    held: set[str] = set()
    found = []
    for pipe in _pipelines(words):
        if (got := _one(pipe, held)) is not None:
            found.append(got)
        for word in pipe[0].words:
            if not (given := re.match(r"(\w+)=", word)):
                break
            (held.add if SHOWN in word else held.discard)(given[1])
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
