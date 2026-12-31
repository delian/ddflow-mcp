"""What a triage probe must say to be believed (split out of `triaging.py`, which passed the 30k file-size
ratchet when Be259c1167a added the refutation floor): the shapes that name a test, a file, a script run or
a commit, and the two bars built on them -- `_checkable` (a flip of a refuted finding to confirmed,
B9ce0128a19) and `_refutable` (every refutation, Be259c1167a)."""

from __future__ import annotations

import re
import shlex
from typing import Any

_NODE = re.compile(r"[\w./-]+\.py::[^\s`]+")


_PY_PATH = re.compile(r"[\w./-]+\.py\b(?:::[\w:.\[\]-]+)?")


# B9a1eb6fbd8: a wildcard path is not stripped with _PY_PATH, so recognize it before
# _BARE_TEST mistakes its final test_-prefixed segment for a defined test name.
_PY_GLOB = re.compile(r"(?<![\w./-])[\w./?*\[\]-]*[*?\[][\w./?*\[\]-]*\.py\b")


_EMPHASIZED = re.compile(r"(\*{1,3})\w[\w./-]*\.py")


def _wildcard_path(prose: str) -> re.Match[str] | None:
    """The first wildcard `.py` path in ``prose``, or None. A name wrapped in markdown emphasis
    (`**d1.py**`, `*d1.py:12*`) is not one: its opening stars are closed by the same run right
    after the name (and a line number); `*test.py` alone stays a glob."""
    for glob in _PY_GLOB.finditer(prose):
        opening = _EMPHASIZED.fullmatch(glob.group(0))
        closing = (
            rf"(?::[0-9]+(?:[:-][0-9]+)*)?{re.escape(opening.group(1))}(?![\w*])" if opening else ""
        )
        if not (closing and re.match(closing, prose[glob.end() :])):
            return glob
    return None


_RUN_ARG = re.compile(r"(?:-k\s+|\./|make\s+)\S+")  # an expression or script run, not a test name


_BARE_TEST = re.compile(r"\btest_\w+")


_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_CHECKABLE_WORDS = 3  # a described run ("ran pytest -k expr, it passes") is a command's account


def _checkable(probe: str) -> bool:
    """Can a probe be looked at later: it names a test, a file path or a commit sha, or says what
    was run in at least a few words (B9ce0128a19: ``x`` confirmed four findings; Be259c1167a: ``x``
    refuted one, so every refutation is held to it too)."""
    text = probe.strip()
    return bool(
        _NODE.search(text)
        or _BARE_TEST.search(text)
        or _PY_PATH.search(text)
        or _SHA.search(text)
        or "/" in text
        or len(text.split()) >= _CHECKABLE_WORDS
    )


def _location_markup(before: str, opening: str, after: str) -> bool:
    """Recognize emphasis attached to a label and the start of a table cell."""
    emphasis = ("", "*", "**", "***")
    if before.endswith(":") and opening in emphasis[1:]:
        closing = rf"(?::[0-9]+(?:[:-][0-9]+)*)?{re.escape(opening)}(?![\w*])"
        return re.match(closing, after) is not None
    if opening.startswith("|") and opening.lstrip("|") in emphasis:
        left = before.rsplit("\n", 1)[-1].lstrip()
        right = after.partition("\n")[0].rstrip()
        return left.startswith("|") and right.endswith("|")
    return False


def _probe_mentions_location(probe: str, finding_dict: dict[str, Any]) -> bool:
    """Accept a named path or basename, including in emphasis or a table cell."""
    if finding_dict.get("malformed"):
        return True
    path = str(finding_dict.get("location") or "").split(":", 1)[0].strip()
    if not path:
        return True
    parts = path.split()
    if len(parts) == 2 and _PY_PATH.fullmatch(parts[0]) and _BARE_TEST.fullmatch(parts[1]):
        # A finding may cite ``path.py test_name`` instead of a pytest node id.
        # Other whitespace-bearing locations stay whole.
        path = parts[0]

    def named(name: str) -> bool:
        pattern = rf"(?<![\w./\\)\]-])(?:\./|/)?{re.escape(name)}(?![\w-]|\.\w)"
        for match in re.finditer(pattern, probe):
            prefix = probe[: match.start()]
            glue = re.search(r"[@+~%#$&^|!*\"'`]*\Z", prefix)[0]
            before = prefix.removesuffix(glue)
            if not glue or not before or before[-1] in " \t\n([{<":
                return True
            if not re.search(r"[@+~%#$&^|!*]", glue):
                return True
            if _location_markup(before, glue, probe[match.end() :]):
                return True
        return False

    return named(path) or named(path.rsplit("/", 1)[-1])


#: A file path: an explicit root, at least two relative directories with a named final segment,
#: an uppercase basename below a lowercase directory such as docs/README, or a nonnumeric
#: extension. Numeric slash chains, bare ratios and prose alternatives are not paths.
_FILE = re.compile(
    r"(?<![\w./-])(?!(?i:n/a|yes/no|and/or|true/false|on/off|read/write|e\.g\.?|i\.e\.?)\b)"
    r"(?:(?:/|\.{1,2}/)[\w.-]+(?:/[\w.-]+)*|/?(?:[\w.-]+/){2,}(?=[\w.-]*[A-Za-z_])[\w.-]+|"
    r"/?(?=(?:[a-z0-9_.-]*[a-z]){2})[a-z0-9_.-]+/[A-Z][A-Z0-9_-]+|"
    r"(?!\d+(?:\.\d+)*\.)/?(?:[\w.-]+/)*[\w.-]*\.[A-Za-z]\w*)\b"
)
#: A commit sha in a refutation: letters and digits, so neither a word ("defaced") nor a
#: number (a date) is one.
_COMMIT = re.compile(r"\b(?=[a-f]*[0-9])(?=[0-9]*[a-f])[0-9a-f]{7,40}\b")
#: A span between backticks, on one line, and an unterminated span through end of line.
_QUOTED = re.compile(r"`([^`\n]*)`")
_MULTILINE_QUOTED = re.compile(r"`[^`]*\n[^`]*`", re.DOTALL)
_UNTERMINATED_QUOTED = re.compile(r"`[^`\n]*$", re.MULTILINE)
#: A report about a command, rather than a command to run again. Backticks are evidence markup;
#: wrapping a negation or prose in them does not turn it into a real command.
_PROSE_COMMAND_START = re.compile(
    r"^(?:a|an|the|this|that|it|not|no|never|did|ran|running|works)\b", re.IGNORECASE
)
_SHELL_OPERATOR = re.compile(r"&&|\|\||[|><;()&]")


def _has_shell_operators(command: str) -> bool:
    """Does an unquoted, unescaped operator make this more than one simple command?"""
    masked: list[str] = []
    quote: str | None = None
    escaped = False
    for char in command:
        if escaped:
            masked.append(" ")
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            masked.append(" ")
            continue
        if quote is not None:
            masked.append(" ")
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            masked.append(" ")
        else:
            masked.append(char)
    return _SHELL_OPERATOR.search("".join(masked)) is not None


#: Runners whose `run` subcommand always needs a script name (unlike e.g. `cargo run`).
_RUN_NEEDS_SCRIPT = {
    ("bun", "run"),
    ("go", "run"),
    ("npm", "run"),
    ("pnpm", "run"),
    ("yarn", "run"),
    ("uv", "run"),
    ("poetry", "run"),
}
#: Options before a runner's script. Unknown leading options are refused conservatively; after
#: the script, options belong to that script and need no interpretation here.
_RUN_OPTIONS_WITH_VALUE = {
    "-p",
    "-w",
    "--config-setting",
    "--cwd",
    "--directory",
    "--extra-index-url",
    "--filter",
    "--group",
    "--index",
    "--index-url",
    "--prefix",
    "--project",
    "--python",
    "--with",
    "--with-requirements",
    "--workspace",
}
_RUN_FLAGS = {"--frozen", "--if-present", "--locked", "--no-project", "--no-sync", "--silent"}
_PYTHON_OPTIONS_WITH_VALUE = {"-W", "-X", "--check-hash-based-pycs"}
_PYTHON_NAME = re.compile(r"python\d*(?:\.\d+)*")
_ENV_OPTIONS_WITH_VALUE = {"-u", "--unset", "-C", "--chdir"}
_ENV_FLAGS = {"-0", "--null", "-i", "--ignore-environment", "-v", "--debug"}
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
#: D-refutation-structured-form-2026-11-28 makes backticks the author's command delimiter.
#: Validate shell syntax and incomplete runner shapes, not a configurable or hard-coded command
#: allowlist, and never the host's PATH.


def _runner_option_width(arg: str) -> int | None:
    option, equals, _value = arg.partition("=")
    if option in _RUN_OPTIONS_WITH_VALUE:
        return 1 if equals else 2
    if arg in _RUN_FLAGS and not equals:
        return 1
    return None


def _runner_run_index(words: list[str], runner_index: int) -> int | None:
    """The run subcommand after a known runner's leading options."""
    if (words[runner_index].rsplit("/", 1)[-1], "run") not in _RUN_NEEDS_SCRIPT:
        return None
    index = runner_index + 1
    while index < len(words):
        arg = words[index]
        if arg == "run":
            return index
        if not arg.startswith("-"):
            return None
        width = _runner_option_width(arg)
        if width is None:
            return None
        index += width
    return None


def _malformed_runner_run(words: list[str]) -> bool:
    """Did a known runner try to use run after an option this parser cannot validate?"""
    if (words[0].rsplit("/", 1)[-1], "run") not in _RUN_NEEDS_SCRIPT:
        return False
    index = 1
    while index < len(words):
        arg = words[index]
        if arg == "run" or not arg.startswith("-"):
            return False
        width = _runner_option_width(arg)
        if width is None:
            return "run" in words[index + 1 :]
        if index + width > len(words):
            return True
        option, equals, value = arg.partition("=")
        if option in _RUN_OPTIONS_WITH_VALUE and ((equals and not value) or value == "run"):
            return True
        if words[index + 1 : index + width] == ["run"]:
            return True
        index += width
    return False


def _runner_script_index(args: list[str]) -> int | None:
    """The script's position after runner options, or None when it is absent or invalid."""
    index = 0
    while index < len(args):
        arg = args[index]
        if not arg.startswith("-"):
            return index
        width = _runner_option_width(arg)
        if width is None:
            # Unlisted runner-version switches are boolean unless known to take a
            # value; a following script is still required (go run -race ./cmd/app).
            index += 1
            continue
        option, equals, value = arg.partition("=")
        if option in _RUN_OPTIONS_WITH_VALUE and equals and not value:
            return None
        index += width
    return None


def _runner_invocation(words: list[str]) -> tuple[int | None, int | None]:
    """The launched runner's run subcommand and script positions, if they exist."""
    run_index = _runner_run_index(words, 0)
    if run_index is None:
        return None, None
    script = _runner_script_index(words[run_index + 1 :])
    return run_index, run_index + 1 + script if script is not None else None


def _is_python(word: str) -> bool:
    return _PYTHON_NAME.fullmatch(word.rsplit("/", 1)[-1]) is not None


def _invokes_pytest(words: list[str], index: int) -> bool:
    """Is this token the invoked pytest, rather than another command's argument?"""
    if words[index].rsplit("/", 1)[-1] not in {"pytest", "py.test"}:
        return False
    if index == 0:
        return True
    if index == 1:
        return False
    if _is_python(words[0]) and words[index - 1] == "-m":
        return True
    _run_index, script_index = _runner_invocation(words)
    if script_index == index:
        return True
    return (
        script_index is not None
        and script_index < index - 1
        and _is_python(words[script_index])
        and words[index - 1] == "-m"
    )


def _python_operand_missing(words: list[str], python_index: int) -> bool:
    """Does Python -m or -c lack its argument after any interpreter options?"""
    index = python_index + 1
    while index < len(words):
        arg = words[index]
        if not arg.startswith("-"):
            return False
        if arg in {"-m", "-c"}:
            return index + 1 == len(words) or words[index + 1].startswith("-")
        option, equals, value = arg.partition("=")
        if option in _PYTHON_OPTIONS_WITH_VALUE:
            if equals:
                if not value:
                    return True
                index += 1
            else:
                if index + 1 == len(words) or words[index + 1].startswith("-"):
                    return True
                index += 2
        else:
            index += 1
    return False


def _invokes_python(words: list[str], index: int) -> bool:
    """Is this token the launched interpreter, rather than another command's argument?"""
    if not _is_python(words[index]):
        return False
    if index == 0:
        return True
    _run_index, script_index = _runner_invocation(words)
    return script_index == index


def _env_words(words: list[str]) -> list[str]:
    index = 1
    while index < len(words):
        arg = words[index]
        if arg == "--":
            index += 1
            break
        if _ENV_ASSIGNMENT.match(arg):
            index += 1
            continue
        if not arg.startswith("-"):
            break
        option, equals, _value = arg.partition("=")
        if option in {"-S", "--split-string"}:
            if equals:
                payload = _value
                index += 1
            elif index + 1 < len(words):
                payload = words[index + 1]
                index += 2
            else:
                return []
            try:
                return shlex.split(payload) + words[index:]
            except ValueError:
                return []
        if option in _ENV_OPTIONS_WITH_VALUE:
            index += 1 if equals else 2
        elif arg in _ENV_FLAGS and not equals:
            index += 1
        else:
            return []
    return words[index:]


_TIME_OPTIONS_WITH_VALUE = {"-f", "--format", "-o", "--output"}
_TIME_FLAGS = {"-a", "--append", "-p", "--portability", "-q", "--quiet", "-v", "--verbose"}
_SUDO_OPTIONS_WITH_VALUE = {
    "-u",
    "--user",
    "-g",
    "--group",
    "-h",
    "--host",
    "-p",
    "--prompt",
    "-C",
    "--close-from",
    "-D",
    "--chdir",
    "-R",
    "--rundir",
    "-T",
    "--command-timeout",
    "-U",
    "--other-user",
}
_SUDO_FLAGS = {
    "-E",
    "--preserve-env",
    "-H",
    "--set-home",
    "-i",
    "--login",
    "-s",
    "--shell",
    "-S",
    "--stdin",
    "-n",
    "--non-interactive",
    "-v",
    "--validate",
}


def _wrapper_words(words: list[str], options: set[str], flags: set[str]) -> list[str]:
    """The command after a bounded time/sudo option grammar, without naming its runner."""
    index = 1
    while index < len(words):
        arg = words[index]
        if arg == "--":
            return words[index + 1 :]
        if not arg.startswith("-"):
            break
        option, equals, value = arg.partition("=")
        if option in options:
            if (equals and not value) or (not equals and index + 1 == len(words)):
                return []
            index += 1 if equals else 2
        elif option in flags:
            # Boolean flags may carry an optional value (sudo --preserve-env=HOME).
            index += 1
        else:
            # New wrapper versions add boolean switches; only value-taking options
            # need names here. Unknown switches self-describe as flags, never as
            # host-dependent runner allowlist entries.
            index += 1
    return words[index:]


def _launched_words(words: list[str], *, runners: bool = True) -> list[str]:
    """Unwrap assignments, env and time/sudo, optionally stopping before runner scripts."""
    current = words
    for _ in range(len(words)):
        while current and _ENV_ASSIGNMENT.match(current[0]):
            current = current[1:]
        if not current:
            return []
        name = current[0].rsplit("/", 1)[-1]
        if name == "time":
            current = _wrapper_words(current, _TIME_OPTIONS_WITH_VALUE, _TIME_FLAGS)
            continue
        if name == "sudo":
            current = _wrapper_words(current, _SUDO_OPTIONS_WITH_VALUE, _SUDO_FLAGS)
            continue
        if name == "env":
            current = _env_words(current)
            continue
        if not runners:
            return current
        _run_index, script_index = _runner_invocation(current)
        if script_index is None:
            return current
        script_name = current[script_index].rsplit("/", 1)[-1]
        if script_name in {"env", "time", "sudo"}:
            if script_name == "env":
                unwrapped = _env_words(current[script_index:])
            elif script_name == "time":
                unwrapped = _wrapper_words(
                    current[script_index:], _TIME_OPTIONS_WITH_VALUE, _TIME_FLAGS
                )
            else:
                unwrapped = _wrapper_words(
                    current[script_index:], _SUDO_OPTIONS_WITH_VALUE, _SUDO_FLAGS
                )
            current = current[:script_index] + unwrapped
        elif (script_name, "run") not in _RUN_NEEDS_SCRIPT:
            return current
        else:
            current = current[script_index:]
    return []


def _missing_required_argument(words: list[str]) -> bool:
    """Do the parts after a runner or pytest selection flag still lack its operand?"""
    words = _launched_words(words)
    if not words:
        return True
    if _malformed_runner_run(words):
        return True
    run_index, script_index = _runner_invocation(words)
    if run_index is not None and script_index is None:
        return True
    pytest = False
    for index, word in enumerate(words):
        if _invokes_pytest(words, index):
            pytest = True
        if _invokes_python(words, index) and _python_operand_missing(words, index):
            return True
        if (
            pytest
            and word in {"-k", "-m"}
            and (index + 1 == len(words) or words[index + 1].startswith("-"))
        ):
            return True
    return False


def _quotes_a_command(probe: str) -> bool:
    """Is a complete command marked in ``probe``: between backticks, with its argument
    (``make test``) or as a path (``./check``). Quoted prose, negations, placeholders and runners
    missing their required argument remain uncheckable."""
    for span in _QUOTED.findall(probe):
        command = span.strip()
        try:
            words = shlex.split(command)
        except ValueError:
            continue
        if not words or not re.search("[A-Za-z]", command) or _PROSE_COMMAND_START.match(command):
            continue
        if _has_shell_operators(command):
            continue
        if _PROSE_COMMAND_START.match(" ".join(_launched_words(words))):
            continue
        wrapped = _launched_words(words, runners=False)
        path = len(wrapped) == 1 and _FILE.fullmatch(wrapped[0]) is not None
        if path:
            return True
        if len(wrapped) <= 1 or _missing_required_argument(words):
            continue
        return True

    return False


def _evidence_text(probe: str) -> str:
    """Hide invalid multiword commands from the other evidence shapes: an executable's own
    path must not certify that a command missing its operand actually ran. A multiline or
    unterminated command span is wholly hidden: no file-looking content inside it certifies
    the malformed command, while evidence outside the span remains visible."""
    text = _MULTILINE_QUOTED.sub(" ", probe)
    complete: list[str] = []
    sentinel = "\x00"
    while sentinel in probe:
        sentinel += "\x00"

    def protect(match: re.Match[str]) -> str:
        if len(match.group(1).split()) > 1 and not _quotes_a_command(match.group(0)):
            return " "
        complete.append(match.group(0))
        return f"{sentinel}{len(complete) - 1}{sentinel}"

    text = _QUOTED.sub(protect, text)
    text = _UNTERMINATED_QUOTED.sub(" ", text)
    marker = re.escape(sentinel) + r"(\d+)" + re.escape(sentinel)
    return re.sub(marker, lambda match: complete[int(match.group(1))], text)


#: What the refusal asks for.
REFUTATION_FORM = (
    "a test id (tests/test_x.py::test_y), a file path, a commit sha, or the command that ran "
    "with its argument between backticks (in a shell, single-quote the probe so the backticks reach ddflow)"
)


def _refutable(probe: str) -> bool:
    """Can a REFUTATION be checked later (Be259c1167a): it names a test, a file, a commit, or a
    command between backticks (D-refutation-structured-form-2026-11-28). Prose is never read for
    commands, and there is no word-count allowance (unlike `_checkable`): a refutation can pass
    a gate."""
    shapes = (_NODE, _BARE_TEST, _PY_PATH, _FILE, _COMMIT)
    text = _evidence_text(probe)
    return any(shape.search(text) for shape in shapes) or _quotes_a_command(probe)
