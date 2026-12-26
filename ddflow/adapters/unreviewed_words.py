"""How unreviewed code's git commands are read: which options and words ask, which change, and
which files they name. Only words, no file is looked at (`unreviewed_git` does that).

A command is let through when every part of it is known here to read, or to change nothing that is
shared; one this module does not know is refused, not guessed at."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

#: git commands that only read, with any argument but those of `_GIT_CHANGING`; a file they are
#: told to write is judged by itself (`_written_files`).
_GIT_READS = frozenset(
    "annotate archive blame cat-file check-attr check-ignore check-mailmap check-ref-format cherry "
    "count-objects describe diff diff-files diff-index diff-tree fmt-merge-msg for-each-ref grep "
    "help interpret-trailers log ls-files ls-remote ls-tree merge-base name-rev patch-id "
    "range-diff rev-list rev-parse shortlog show show-branch show-ref status var version "
    "whatchanged".split()
)
#: The beginnings of options that make one of them write after all (git takes `--in` as well).
_GIT_CHANGING = {
    "interpret-trailers": ("--in", "--trim"),
    "describe": ("--dirty", "--broken"),  # they write the index, and cannot be told not to
}
#: git commands that, told to write a file, write that file and nothing else.
_GIT_ON_FILES = ("bundle", "config", "merge-file")
#: git commands that read or write: a question is a call whose every option is listed here ("="
#: after a name: it takes the next word unless its value is attached) and whose words fit
#: `_question`. Any other form is refused, one this list does not know included.
_GIT_ASKS: dict[str, frozenset[str]] = {
    "branch": frozenset(
        "--list -l --show-current --contains= --no-contains= --merged= --no-merged= --points-at= "
        "--format= --sort= -a --all -r --remotes -v -vv --verbose --no-color --no-column".split()
    ),
    "config": frozenset(
        "--get --get-all --get-regexp --get-urlmatch --list -l -z --null --name-only --show-origin "
        "--show-scope --type= --bool --int --path --local --global --system --worktree --file= -f= "
        "--default= --includes --no-includes".split()
    ),
    "notes": frozenset(["--ref="]),
    "reflog": frozenset("--format= --pretty= --date= -n= --all --no-abbrev".split()),
    "remote": frozenset("-v --verbose --all --push -n".split()),
    "stash": frozenset("--format= --pretty= --date= -p --stat --name-only --name-status".split()),
    "submodule": frozenset("--recursive --cached --quiet -q".split()),
    "symbolic-ref": frozenset("--short -q --quiet --recurse --no-recurse".split()),
    "tag": frozenset(
        "--list -l --contains= --no-contains= --merged= --no-merged= --points-at= --format= "
        "--sort= -n --no-color --no-column".split()
    ),
    "worktree": frozenset("--porcelain -z -v --verbose".split()),
}
#: For those that name what they do by their first word: the words that ask.
_FIRST_WORD = {
    "notes": ("list", "show"),
    "reflog": ("show", "exists"),
    "remote": ("get-url", "show"),
    "stash": ("list", "show"),
    "submodule": ("status",),
    "worktree": ("list",),
}
#: What makes `branch NAME`, `tag NAME` or `config KEY VALUE` a question and not a change.
_ASKED = {
    "branch": (
        "--list",
        "-l",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    ),
    "tag": (
        "--list",
        "-l",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
    ),
    "config": ("--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"),
}
#: What git may do inside a temporary detached worktree of the lane: it moves that worktree's own
#: HEAD, index and files, and no name (branch, tag, stash) the other checkouts share.
_GIT_IN_SCRATCH = frozenset("add cherry-pick commit merge reset".split())
#: The options `worktree add` and `worktree remove` may have there; one that is not
#: listed may make a branch, in one of several spellings.
_SCRATCH_OPTIONS = frozenset("--detach --quiet -q --force -f --no-checkout --".split())
#: The options of `git init` and `git clone`: those that take the next word, and the others.
_MAKING_VALUED = frozenset(
    "-b --initial-branch --branch --template -o --origin --depth --reference --filter -c --config "
    "-j --jobs -u --upload-pack --object-format --ref-format --shallow-since "
    "--shallow-exclude --bundle-uri --server-option --revision".split()
)
_MAKING_PLAIN = frozenset(
    "-q --quiet --bare --mirror --shared -s -l --local --no-local --no-hardlinks --no-checkout -n "
    "--single-branch --no-single-branch --no-tags --tags -v --verbose --progress --recursive "
    "--recurse-submodules --dissociate --sparse --shallow-submodules --reject-shallow".split()
)
#: git's own options: those that take the next word, and those that change nothing. A call with
#: any other is refused: where it works could not be told.
_GIT_VALUED = frozenset("-C -c --git-dir --work-tree --namespace --config-env".split())
_GIT_PLAIN = frozenset(
    "--no-pager -P -p --paginate --no-optional-locks --literal-pathspecs --no-replace-objects "
    "--glob-pathspecs --noglob-pathspecs --icase-pathspecs --bare --version --help -h -v "
    "--exec-path --html-path --info-path --man-path --no-lazy-fetch".split()
)


def _options(words: list[str]) -> list[str]:
    """The options among ``words``: what follows "--" is no option."""
    end = words.index("--") if "--" in words else len(words)
    return [w for w in words[:end] if w.startswith("-")]


def _strange(name: str, value: str) -> bool:
    """An option of git's own that this guard does not know, or one that sends it to other files."""
    if name not in _GIT_VALUED and name not in _GIT_PLAIN:
        return True
    return name == "--config-env" or (name == "-c" and _redirects(value))


def _redirects(setting: str) -> bool:
    """Whether a setting names another checkout, or a file that may name one."""
    return setting.lower().startswith(("core.worktree", "include"))


def _split(verb: str, rest: list[str]) -> tuple[list[str], list[str]]:
    """(the options, the other words) of a command in `_TAKES_NEXT`: the word an option takes for
    its value is neither, and after "--" there are no options."""
    options, words, left = [], [], iter(rest)
    for word in left:
        if word == "--":
            words += left
        elif word[:1] != "-" or word == "-":
            words.append(word)
        else:
            options.append(word)
            if word in _TAKES_NEXT[verb]:
                next(left, "")
    return options, words


#: The options that take the next word, of the commands whose files stand among their words.
_TAKES_NEXT = {
    "bundle": ("--version",),
    "merge-file": ("-L", "--label", "--marker-size", "--diff-algorithm"),
    "worktree": ("-b", "-B", "--reason", "--expire"),
}


def _prints(rest: list[str]) -> bool:
    """Whether `merge-file` prints the result: `-p`, alone or among other letters, `--stdout`."""
    options, _words = _split("merge-file", rest)
    # What follows an "L" is a label (`-Lupstream`), whatever its letters.
    return any(o == "--stdout" or (o[1:2] != "-" and "p" in o.partition("L")[0]) for o in options)


def _written_files(verb: str, rest: list[str]) -> list[str]:
    """What a git command is told to write: its answer, a setting, a merge, a bundle, a checkout."""
    if verb in _TAKES_NEXT:
        words = _split(verb, rest)[1]
        if verb == "merge-file":  # into the first of its three files
            return [] if _prints(rest) else words[:1] or ["."]
        action, named = words[:1], words[1:]
        if verb == "worktree":  # `add PATH [COMMIT]`, `move FROM TO`
            return named[:1] if action == ["add"] else named if action == ["move"] else []
        return named[:1] if action == ["create"] else []
    if verb == "config" and _git_reads(verb, rest):
        return []
    return _by_option(verb, rest)


def _by_option(verb: str, rest: list[str]) -> list[str]:
    """The files named by the option of ``verb`` for one: attached to it, or the next word. A long
    option may be shortened."""
    long, shortest, short = _NAMES_A_FILE.get(verb, ("--output", len("--output"), ""))
    files = []
    for at, word in enumerate(rest):
        name, attached, value = word.partition("=")
        following = rest[at + 1 : at + 2]
        if name.startswith("--"):
            if len(name) >= shortest and long.startswith(name):
                files += [value] if attached else following
        elif short and word.startswith(short):
            files += [word[len(short) :]] if word != short else following
    return files


#: verb -> (the long option that names a file it writes, the fewest letters git takes for it, the
#: short one). Every other verb has `--output`, never shortened.
_NAMES_A_FILE = {
    "archive": ("--output", len("--o"), "-o"),
    "config": ("--file", len("--fil"), "-f"),
}


def _git_words(words: list[str]) -> tuple[list[tuple[str, str]], str, list[str]]:
    """(git's own options with their values, the command, its arguments)."""
    options: list[tuple[str, str]] = []
    left: Iterator[str] = iter(words)
    for word in left:
        if word in _GIT_VALUED:
            options.append((word, next(left, "")))
        elif word.startswith("-"):
            name, _, value = word.partition("=")
            options.append((name, value))
        else:
            return options, word, list(left)
    return options, "", []


def _made_at(place: Path, verb: str, rest: list[str]) -> tuple[Path, str]:
    """(the folder `git init` or `git clone` called in ``place`` makes, the folder it keeps the
    repository in when that is named apart)."""
    apart = ""
    for at, word in enumerate(rest):
        name, attached, value = word.partition("=")
        if name.startswith("--se"):  # --separate-git-dir, which git takes shortened
            apart = value if attached else "".join(rest[at + 1 : at + 2])
    named, left = [], iter(rest)
    for word in left:
        if word in _MAKING_VALUED or (word.startswith("--se") and "=" not in word):
            next(left, "")
        elif not word.startswith("-"):
            named.append(word)
    apart = str(place / apart) if apart else ""
    if verb == "init":
        return place / (named[0] if named else "."), apart
    source = named[0].rstrip("/") if named else "."
    made = named[1] if len(named) > 1 else Path(source).name.removesuffix(".git")
    return place / made, apart


def _known_making(rest: list[str]) -> bool:
    """Whether every option of an `init` or `clone` is one whose words are told apart here."""
    return all(
        w.partition("=")[0] in _MAKING_VALUED
        or w.partition("=")[0] in _MAKING_PLAIN
        or w.startswith("--se")
        for w in _options(rest)
    )


def _git_reads(verb: str, rest: list[str]) -> bool:
    if verb in _GIT_READS:
        return not any(
            w.startswith(_GIT_CHANGING.get(verb, ("--in-place",))) for w in _options(rest)
        )
    if verb == "bundle":
        return rest[:1] in (["list-heads"], ["verify"])
    if verb == "merge-file":
        return _prints(rest)
    if verb == "hash-object":
        # `-w` writes the object, alone or among other letters; what follows "t" is a type's name.
        short = [w for w in _options(rest) if not w.startswith("--")]
        return not any("w" in w.partition("t")[0] for w in short)
    known = _GIT_ASKS.get(verb)
    return known is not None and _question(verb, rest, known)


def _question(verb: str, rest: list[str], known: frozenset[str]) -> bool:
    """Whether every option is known to ask, and the words left are those of a question."""
    asked, words, left = set(), [], iter(rest)
    for word in left:
        name, attached, _value = word.partition("=")
        if word == "--":
            words += left  # names from here on, whatever they look like
        elif not word.startswith("-"):
            words.append(word)
        elif f"{name}=" in known:
            asked.add(name)
            if not attached:
                next(left, "")
        elif word in known:
            asked.add(word)
        else:
            return False
    if verb in _FIRST_WORD:
        return words[0] in _FIRST_WORD[verb] if words else verb not in ("stash", "worktree")
    if verb == "symbolic-ref":
        return len(words) == 1
    if asked & set(_ASKED[verb]):
        return True
    # A key alone asks for its value; the name of a branch or a tag alone makes it.
    return len(words) == 1 if verb == "config" else not words
