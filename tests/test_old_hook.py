"""A git hook that ddflow wrote before it marked its own region: install and uninstall take ddflow's lines
only, and every line, block and answer of a person's stays (B-hooks-install-deletes-own-lines-of-old-hook)."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_hook_regions import _hook

from ddflow.adapters import proc
from ddflow.services import enforce as E
from ddflow.services.enforce import oldhook

_SCRIPT = 'exec "/opt/$/o\'connor @1/ddflow" hooks check-commit "$@"'
_SOURCE = (
    'PYTHONPATH="/my src${PYTHONPATH:+:$PYTHONPATH}" '
    'exec "/usr/bin/python3" -m ddflow hooks check-commit "$@"'
)
_ELSE = (
    'elif command -v ddflow >/dev/null 2>&1; then exec ddflow hooks check-commit "$@"; '
    "else echo 'ddflow: not found (the launcher recorded in this hook no longer exists and none is on "
    "PATH), so this check was skipped. Install ddflow, then run: ddflow hooks install' >&2; exit 0; fi"
)
#: Every form ddflow wrote before regions (cf228e4381 to 3220cb085a), from a script and from a source tree.
OLD_LINES = [
    _SCRIPT,
    _SOURCE,
    f'if [ -x "/opt/$/o\'connor @1/ddflow" ]; then {_SCRIPT}; {_ELSE}',
    f'if [ -x "/usr/bin/python3" ] && [ -f "/my src/ddflow/__init__.py" ]; then {_SOURCE}; {_ELSE}',
]


def _old_hook(line: str, before: str = "", after: str = "", shebang: str = "#!/bin/sh") -> str:
    """What ddflow wrote before regions, with a person's lines around it."""
    comments = [x for x in E.hooks._PRE_COMMIT.splitlines() if x.startswith("# ")]
    return (
        "\n".join(
            [
                shebang,
                *filter(None, [before]),
                E.HOOK_MARKER,
                *comments,
                line,
                *filter(None, [after]),
            ]
        )
        + "\n"
    )


@pytest.mark.parametrize("line", OLD_LINES)
def test_an_old_hook_nobody_touched_is_replaced_whole_and_removed_whole(repo, line):
    hook = _hook(repo)
    hook.write_text(_old_hook(line))
    E.install(repo)
    fresh = hook.read_text()
    hook.unlink()
    E.install(repo)
    assert hook.read_text() == fresh
    hook.write_text(_old_hook(line))
    assert f"removed {hook}" in E.uninstall(repo) and not hook.exists()


@pytest.mark.parametrize("line", OLD_LINES)
def test_lines_a_person_added_to_an_old_hook_stay_where_they_are(repo, line):
    hook = _hook(repo)
    old = _old_hook(line, "# mine\nmake before", "make after", "#!/bin/bash")
    hook.write_text(old)
    msg = E.install(repo)
    text = hook.read_text()
    assert text.startswith("#!/bin/bash\n# mine\nmake before\n# ddflow:begin hooks/pre-commit")
    assert text.rstrip().endswith("# ddflow:end hooks/pre-commit\nmake after")
    assert line not in text and "your own lines" in msg
    E.install(repo)
    assert hook.read_text() == text, "a second install changes nothing"
    hook.write_text(old)
    assert "the lines around it stay" in E.uninstall(repo)
    assert hook.read_text().split("\n")[:3] == ["#!/bin/bash", "# mine", "make before"]
    assert "make after" in hook.read_text() and "ddflow" not in hook.read_text()


def test_a_persons_own_call_of_the_check_still_runs_what_follows_it(repo):
    """ddflow's own line ends the script, so it goes below lines that used to run."""
    hook = _hook(repo)
    hook.write_text(
        f"#!/bin/sh\n{E.HOOK_MARKER}\nddflow hooks check-commit || exit 1\nmake my-own-check\n"
    )
    E.install(repo)
    text = hook.read_text()
    mine = "#!/bin/sh\nddflow hooks check-commit || exit 1\nmake my-own-check\n"
    assert text.startswith(mine) and "# ddflow:begin hooks/pre-commit" in text


@pytest.mark.parametrize(
    "mine",
    [
        'exec "/opt/ddflow-wrapper" hooks check-commit "$@"',
        'exec "/opt/ddflow" hooks check-msg "$@"',
        'if [ -x "/opt/ddflow" ] && make mine; then exec "/opt/ddflow" hooks check-commit "$@"; else echo no >&2; exit 0; fi',
        'if [ -x "/opt/ddflow" ]; then A=$(make mine) exec "/opt/ddflow" hooks check-commit "$@"; else echo no >&2; exit 0; fi',
        'if [ -x "/opt/ddflow" ]; then exec "/opt/ddflow" hooks check-commit "$@"; else echo $(make mine) >&2; exit 0; fi',
        'PYTHONSAFEPATH=1 PYTHONPATH= PYTHONPATH=/custom exec "/opt/ddflow" hooks check-commit "$@"',
        """if [ -x "/opt/ddflow" ]; then exec "/opt/ddflow" hooks check-commit "$@"; else echo 'ddflow: not found (call Ann), so this check was skipped. Install ddflow, then run: my setup' >&2; exit 0; fi""",
        OLD_LINES[2].replace('exec "/opt/$', 'exec "/opt/custom'),
        OLD_LINES[3].replace('exec "/usr/bin/python3"', 'exec "/usr/bin/mine"'),
        OLD_LINES[3].replace('PYTHONPATH="/my src', 'PYTHONPATH="/custom'),
        OLD_LINES[0].replace("/$/", "/$HOME/"),
        OLD_LINES[0] + ' || { echo "ddflow check failed" >&2; exit 1; }',
        'PYTHONWARNINGS=error exec "/opt/ddflow" hooks check-commit "$@"',
        'if [ -x "/opt/ddflow" ]; then exec "/opt/ddflow" hooks check-commit "$@"; else echo gone >&2; exit 0; fi',
        'if [ -x "/opt/ddflow" ]; then exec "/opt/ddflow" hooks check-commit "$@"; else echo \'call Ann\' >&2; exit 0; fi',
        'PYTHONPATH="$(make mine)" exec "/opt/ddflow" hooks check-commit "$@"',
    ],
)
def test_a_persons_own_launcher_in_place_of_ddflows_stays(repo, mine):
    hook = _hook(repo)
    hook.write_text(_old_hook(mine))
    E.install(repo)
    assert mine in hook.read_text()
    hook.write_text(_old_hook(mine))
    E.uninstall(repo)
    assert mine in hook.read_text()


@pytest.mark.parametrize("line", OLD_LINES)
def test_an_old_commit_msg_hook_is_known_by_its_own_check(repo, line):
    template, _ = E.hooks._hooks()["commit-msg"]
    hook = _hook(repo, "commit-msg")
    line = line.replace("check-commit", "check-msg")
    hook.write_text(template.format(marker=E.HOOK_MARKER, invocation=line))
    assert f"removed {hook}" in E.uninstall(repo) and not hook.exists()


@pytest.mark.parametrize(("last", "code"), [("false", 1), ("true", 0)])
def test_a_persons_last_line_still_decides_when_it_fails(repo, last, code):
    """It was the end of the script, so its answer was the hook's."""
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\n: ddflow hooks check-commit || exit 1\n{last}\n")
    E.install(repo)
    head, _, _ = hook.read_text().partition("# ddflow:begin")
    hook.write_text(head + "exit 0\n")  # stands for ddflow's line, content with the commit
    assert proc.run([str(hook)], cwd=repo).returncode == code


@pytest.mark.parametrize("installs", [0, 1, 2])
def test_uninstall_gives_back_what_a_person_had(repo, installs):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\nmake mine\n")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\nmake mine\n"


@pytest.mark.parametrize("line", ["", *OLD_LINES])
@pytest.mark.parametrize("installs", [0, 1])
def test_blank_lines_of_a_person_come_back_too(repo, line, installs):
    before, after = "\n\nmake a\n\n\nmake b\n\n", "\n\nmake c\n\n"
    hook = _hook(repo)
    ours = f"{E.HOOK_MARKER}\n" + (f"{line}\n" if line else "")
    hook.write_text(f"#!/bin/sh\n{before}{ours}{after}")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\n{before}{after}"


def test_ddflows_line_above_the_marker_is_a_persons_and_their_last_line_decides(repo):
    comment = E.hooks._PRE_COMMIT.splitlines()[2]
    hook = _hook(repo)
    mine = f'if [ "$RUN_DDFLOW" = 1 ]; then\n{OLD_LINES[0]}\nfi\n'
    hook.write_text(f"#!/bin/sh\n{mine}{E.HOOK_MARKER}\n{comment}\nfalse\n")
    E.install(repo)
    head, _, _ = hook.read_text().partition("# ddflow:begin")
    assert mine in head and comment in head
    hook.write_text(head + "exit 0\n")  # stands for ddflow's line, content with the commit
    assert proc.run([str(hook)], cwd=repo).returncode == 1


@pytest.mark.parametrize("installs", [0, 1])
@pytest.mark.parametrize(
    ("opens", "closes"),
    [
        ('if [ "$RUN" = 1 ]; then', "fi"),
        ("if true; then\n  :\nelse  # not here", "fi"),
        ("for x in 1; do\n", "done"),
        ('if [ "x # y" = "x # y" ]; then', "fi"),
        ("if [ 'x # y' = x\\ \\#\\ y ]; then  # it's so", "fi"),
        ("if [ x#y = x#y ]; then", "fi"),
        ("if", "then :; fi"),
        ("if false; then :; elif", "then :; fi"),
        ("until", "do :; done"),
        ("while true; do", "done"),
        ("until false; do  # again", "done"),
        ("while true\ndo", "done"),
        ("while", "do :; done"),
        ("#!/bin/bash\nfunction check {", "}"),
        ("check() {", "}"),
        ("(", ")"),
        ("true &&", "true"),
        ("case $RUN in\n1)", ";;\nesac"),
    ],
)
def test_a_block_that_held_only_ddflows_line_still_parses(repo, opens, closes, installs):
    hook = _hook(repo)
    ours = f"{E.HOOK_MARKER}\n{OLD_LINES[0]}"
    shebang = "" if opens.startswith("#!") else "#!/bin/sh\n"
    hook.write_text(f"{shebang}{opens}\n{ours}\n{closes}\necho reached\n")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    hook.chmod(0o755)
    ran = proc.run([str(hook)], cwd=repo, capture_output=True, text=True, timeout=20)
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, "reached\n", "")
    assert "ddflow" not in hook.read_text()


@pytest.mark.parametrize("installs", [0, 1])
@pytest.mark.parametrize(
    "last",
    [
        "false\n# then",
        "false\n\n  # a && b &&",
        "false  # else; then",
        "false;# &&",
        "false '#' # \"; then",
        "echo x | grep then",
        "echo x | grep {",
        "test a = do",
    ],
)
def test_a_last_line_that_opens_no_block_keeps_its_answer(repo, last, installs):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\n{last}\n")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\n{last}\n"
    hook.chmod(0o755)
    assert proc.run([str(hook)], cwd=repo, capture_output=True).returncode == 1


def _unmarked(repo: Path, mine: str) -> Path:
    """An old hook without ddflow's own line: install puts a guard between ``mine`` and its region."""
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\n{mine}")
    E.install(repo)
    E.install(repo)
    assert hook.read_text().count("# ddflow:guard ") == 1 + mine.count("# ddflow:guard ")
    return hook


@pytest.mark.parametrize("shebang", ["#!/usr/bin/python3", "#!/usr/bin/env -S bash -e"])
def test_a_script_no_shell_can_check_is_given_back_as_it_was(repo, shebang):
    hook = _hook(repo)
    hook.write_text(f"{shebang}\nmine\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\nmore\n")
    E.uninstall(repo)
    assert hook.read_text() == f"{shebang}\nmine\nmore\n"


@pytest.mark.parametrize("line", OLD_LINES)
@pytest.mark.parametrize("installs", [0, 1])
def test_ddflows_lines_are_known_when_a_person_indented_them(repo, line, installs):
    """Regression for B-hooks-indented-marker-half-known."""
    hook = _hook(repo)
    comment = E.hooks._PRE_COMMIT.splitlines()[2]
    hook.write_text(
        f"#!/bin/sh\nif true; then\n  make a\n  {E.HOOK_MARKER}\n\t{comment}\n    {line}\nfi\n"
    )
    for _ in range(installs):
        E.install(repo)
        assert line not in hook.read_text()
    assert "removed the ddflow pre-commit hook" in E.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\nif true; then\n  make a\nfi\n"


@pytest.mark.parametrize("first", ["#!/bin/sh\n", ""])
def test_a_hook_that_only_names_the_marker_is_not_said_to_be_removed(repo, first):
    """Regression for B-hooks-uninstall-named-marker-no-shebang."""
    hook = _hook(repo)
    text = f"{first}grep -q '{E.HOOK_MARKER}' other && make mine\n"
    hook.write_text(text)
    said = E.uninstall(repo)
    assert "REFUSED" in said and "removed the" not in said and hook.read_text() == text


def test_what_follows_is_not_joined_to_a_bash_pipe_of_both_outputs(repo):
    """Regression for B-hooks-uninstall-joins-after-bash-pipe-both."""
    hook = _hook(repo)
    hook.write_text(f"#!/bin/bash\nprintf 'mine\\n' |&\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\ncat\n")
    E.uninstall(repo)
    hook.chmod(0o755)
    ran = proc.run([str(hook)], cwd=repo, input="own\n", capture_output=True, text=True)
    assert (ran.stdout, ran.returncode) == ("own\n", 0)


@pytest.mark.parametrize("installs", [0, 1])
@pytest.mark.parametrize(
    ("joins", "code"),
    [
        ("true ||", 1),
        ("false &&", 1),
        ("true || # why", 1),
        ("true \\", 1),
        ("true ||\\", 1),
        ("if true; then true ||", 1),
        ("if true; then false ||\n\n", 1),
    ],
)
def test_what_follows_ddflows_line_is_not_joined_to_what_was_before_it(repo, joins, code, installs):
    """`lint || <ddflow>` and then a check: without ddflow's line the check must not hang on lint."""
    hook = _hook(repo)
    end = "\nfi" if joins.startswith("if") else ""
    hook.write_text(f"#!/bin/sh\n{joins}\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\necho ran; false{end}\n")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    hook.chmod(0o755)
    ran = proc.run([str(hook)], cwd=repo, capture_output=True, text=True)
    assert (ran.stdout, ran.returncode, ran.stderr) == ("ran\n", code, "")


def test_ddflows_guard_goes_when_a_person_wrote_below_it(repo):
    """Regression for B-hooks-uninstall-leaves-guard-after-edit."""
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\nfalse\n")
    E.install(repo)
    text = hook.read_text()
    hook.write_text(text.replace("# ddflow:begin", "true\n# ddflow:begin", 1))
    E.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\nfalse\ntrue\n"
    hook.chmod(0o755)
    assert proc.run([str(hook)], cwd=repo).returncode == 0


@pytest.mark.parametrize("below", ["", "make more\n"])
@pytest.mark.parametrize("whose", ["their own", "a copy that fits", "a copy from elsewhere"])
def test_a_persons_own_guard_line_is_not_taken_with_ddflows(repo, whose, below):
    guard = {
        "their own": lambda: "[ $? -eq 0 ] || exit 1\n",
        "a copy that fits": lambda: oldhook.guard("#!/bin/sh\nmake check\n"),
        "a copy from elsewhere": lambda: oldhook.guard("other"),
    }[whose]()
    mine = f"make check\n{guard}make tidy\n"
    hook = _unmarked(repo, mine)
    hook.write_text(hook.read_text().replace("# ddflow:begin", f"{below}# ddflow:begin", 1))
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\n{mine}{below}"


def test_of_two_guards_the_one_that_fits_goes(repo):
    hook = _unmarked(repo, "false\n")
    mine = oldhook.guard("other")
    hook.write_text(hook.read_text().replace("# ddflow:begin", f"{mine}# ddflow:begin", 1))
    said = E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\nfalse\n{mine}"
    assert "ddflow:guard" in said, "the one that stays is named"


@pytest.mark.parametrize("below", ["", "make more\n"])
def test_a_guard_that_cannot_be_shown_to_be_ddflows_stays_and_is_named(repo, below):
    hook = _unmarked(repo, "make check\n")
    text = hook.read_text().replace("make check", "make other")
    hook.write_text(text.replace("# ddflow:begin", f"{below}# ddflow:begin", 1))
    said = E.uninstall(repo)
    assert "# ddflow:guard " in hook.read_text() and "ddflow:guard" in said
    assert hook.read_text().endswith(below) and "make other\n" in hook.read_text()


def test_a_persons_shebang_stays_as_it_does_beside_a_region(repo):
    hook = _hook(repo)
    hook.write_text(_old_hook(OLD_LINES[0], shebang="#!/bin/bash"))
    E.uninstall(repo)
    assert hook.read_text() == "#!/bin/bash\n"


def _copies(repo: Path) -> list[str]:
    return [p.read_text() for p in (repo / ".ddflow/backups").rglob("pre-commit") if p.is_file()]


@pytest.mark.parametrize("act", ["install", "uninstall"])
def test_an_old_hook_is_saved_before_anything_is_taken_from_it(repo, act):
    """Whatever the match takes for ddflow's, the original is still there."""
    hook = _hook(repo)
    old = _old_hook(OLD_LINES[0], after="make mine")
    hook.write_text(old)
    assert ".ddflow/backups/" in getattr(E, act)(repo)
    assert _copies(repo) == [old]
    E.install(repo)
    E.install(repo)
    assert _copies(repo) == [old], "a hook with a region needs no copy"


@pytest.mark.parametrize("act", ["install", "uninstall"])
@pytest.mark.parametrize("inside", [True, False])
def test_of_a_linked_hook_the_file_behind_it_is_saved(repo, tmp_path, act, inside):
    shared = (repo if inside else tmp_path) / "shared-hook"
    old = _old_hook(OLD_LINES[0], after="make mine")
    shared.write_text(old)
    _hook(repo).symlink_to(shared)
    assert ".ddflow/backups/" in getattr(E, act)(repo)
    assert shared.read_text() != old and _hook(repo).is_symlink()
    saved = [p for p in (repo / ".ddflow/backups").rglob("shared-hook") if p.is_file()]
    assert [p.read_text() for p in saved] == [old]


@pytest.mark.parametrize("act", ["install", "uninstall"])
def test_an_old_hook_that_cannot_be_saved_is_left_alone(repo, act, monkeypatch):
    def full(*_a, **_kw):
        raise OSError("no room")

    hook = _hook(repo)
    old = _old_hook(OLD_LINES[0])
    hook.write_text(old)
    monkeypatch.setattr(E.hooks, "make_backup", full)
    said = getattr(E, act)(repo)
    assert "REFUSED" in said and "no room" in said and hook.read_text() == old


def test_without_a_generated_line_only_the_marker_is_ddflows(repo):
    hook = _hook(repo)
    own = f"{E.hooks._PRE_COMMIT.splitlines()[2]}\necho my own step\n"
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\n{own}")
    E.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\n" + own


def test_an_old_hook_with_a_persons_bytes_that_are_not_utf8_is_left_alone(repo):
    hook = _hook(repo)
    raw = _old_hook(OLD_LINES[0], after="echo XX").encode().replace(b"XX", b"\xe9")
    hook.write_bytes(raw)
    assert E.install(repo).startswith("REFUSED") and hook.read_bytes() == raw
    assert "REFUSED" in E.uninstall(repo) and hook.read_bytes() == raw


@pytest.mark.parametrize(
    "mine",
    [
        'exec echo "ddflow hooks check-commit"',
        'PYTHONPATH=/x mytool hooks check-commit "$@"',
        'exec "/opt/ddflow-wrapper" hooks check-commit "$@"',
        'exec "/opt/ddflow" hooks check-msg "$@"',
        'if [ -x "/opt/ddflow" ]; then make mine; exec "/opt/ddflow" hooks check-commit "$@"; fi',
        "# Refuses a commit touching paths that no live ddflow lease held by this agent covers.",
        "# none of [enforce].forbidden_trailers. Does nothing while both are unset.",
    ],
)
def test_a_line_that_only_looks_like_ddflows_is_a_persons(repo, mine):
    hook = _hook(repo)
    hook.write_text(_old_hook(OLD_LINES[0], after=mine))
    E.install(repo)
    assert hook.read_text().rstrip().endswith("# ddflow:end hooks/pre-commit\n" + mine)
    hook.write_text(_old_hook(OLD_LINES[0], after=mine))
    E.uninstall(repo)
    assert mine in hook.read_text()


@pytest.mark.parametrize("where", [b"#!/bin/XXsh", b'exec "/opt/XX/ddflow" hooks'])
def test_any_byte_of_an_old_hook_that_is_not_utf8_is_left_alone(repo, where):
    hook = _hook(repo)
    sane = where.replace(b"XX/", b"").replace(b"XX", b"")
    raw = (
        _old_hook('exec "/opt/ddflow" hooks check-commit "$@"')
        .encode()
        .replace(sane, where.replace(b"XX", b"\xff"), 1)
    )
    assert b"\xff" in raw
    hook.write_bytes(raw)
    assert E.install(repo).startswith("REFUSED") and hook.read_bytes() == raw
    assert "REFUSED" in E.uninstall(repo) and hook.read_bytes() == raw


@pytest.mark.parametrize("line", OLD_LINES)
def test_a_hook_without_a_shebang_gets_none_from_uninstall(repo, line):
    hook = _hook(repo)
    hook.write_text(f"if true; then\n{E.HOOK_MARKER}\n{line}\nfi\nmake mine\n")
    E.uninstall(repo)
    assert hook.read_text() == "if true; then\n:\nfi\nmake mine\n"
    hook.write_text(f"{E.HOOK_MARKER}\n{line}\nmake mine\n")
    E.install(repo)
    assert hook.read_text().startswith("#!/bin/sh\n# ddflow:begin")


@pytest.mark.parametrize("installs", [0, 1])
@pytest.mark.parametrize("fails", ["no shell", "no answer"])
def test_a_hook_whose_rest_cannot_be_checked_is_left_alone(repo, installs, fails, monkeypatch):
    real = proc.run

    def none(argv, *args, **kw):
        if argv[-1] == "-n":
            raise proc.TimeoutExpired("sh", 10)
        return real(argv, *args, **kw)

    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\nif true; then\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\nfi\n")
    for _ in range(installs):
        E.install(repo)
    was = hook.read_text()
    if fails == "no shell":
        monkeypatch.setattr(oldhook, "which", lambda _c: None)
    else:
        monkeypatch.setattr(oldhook.proc, "run", none)
    said = E.uninstall(repo)
    assert "REFUSED" in said and "could not check" in said and hook.read_text() == was


@pytest.mark.parametrize("mine", ["", "# only a comment\n", "make mine\n"])
def test_a_hook_with_nothing_of_a_persons_around_the_line_needs_no_shell(repo, mine, monkeypatch):
    monkeypatch.setattr(oldhook, "which", lambda _c: None)
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{mine}{E.HOOK_MARKER}\n{OLD_LINES[0]}\n")
    E.install(repo)
    assert "REFUSED" not in E.uninstall(repo)
    assert (hook.read_text() if hook.exists() else "#!/bin/sh\n") == f"#!/bin/sh\n{mine}"


def test_a_comment_that_names_the_region_is_not_its_begin(repo):
    mine = "## ddflow:begin hooks/pre-commit example\n(exit 7)\n"
    hook = _unmarked(repo, mine)
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\n{mine}"


@pytest.mark.parametrize("installs", [0, 1])
def test_a_line_that_waits_for_ddflows_as_the_last_still_parses(repo, installs):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\ntrue &&\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\n")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    hook.chmod(0o755)
    ran = proc.run([str(hook)], cwd=repo, capture_output=True, text=True)
    assert (ran.returncode, ran.stderr) == (0, "")


@pytest.mark.parametrize("installs", [0, 1])
@pytest.mark.parametrize("line", OLD_LINES[2:])
@pytest.mark.parametrize("calls", ["", "check\necho reached\n"])
def test_a_function_whose_body_was_ddflows_line_still_parses(repo, line, calls, installs):
    """A launcher with `if` is a whole command, so it can be a function's body without braces."""
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\ncheck()\n{E.HOOK_MARKER}\n{line}\n{calls}")
    for _ in range(installs):
        E.install(repo)
    E.uninstall(repo)
    assert "ddflow" not in hook.read_text()
    hook.chmod(0o755)
    ran = proc.run([str(hook)], cwd=repo, capture_output=True, text=True, timeout=20)
    assert (ran.returncode, ran.stderr) == (0, "")
    assert ran.stdout == ("reached\n" if calls else "")


def test_uninstall_never_writes_a_script_the_shell_refuses(repo):
    """Nothing that fits in the gap makes this one parse: it was broken before."""
    hook = _hook(repo)
    was = f"#!/bin/sh\nif true; then\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\nmake mine )\n"
    hook.write_text(was)
    said = E.uninstall(repo)
    assert "REFUSED" in said and "does not parse" in said and hook.read_text() == was


@pytest.mark.parametrize("act", ["install", "uninstall"])
@pytest.mark.parametrize("mine", ["grep -q '{}' other && make mine\n", "make mine  {}\n"])
def test_a_hook_that_only_names_the_marker_is_not_ddflows(repo, act, mine):
    hook = _hook(repo)
    was = f"#!/bin/sh\n{mine.format(E.HOOK_MARKER)}"
    hook.write_text(was)
    said = getattr(E, act)(repo)
    assert "REFUSED" in said and "not managed by ddflow" in said and hook.read_text() == was
    assert E.armed(repo).via == ""


@pytest.mark.parametrize(
    ("end", "taken"), [("\\", False), ("\\\\", True), ("", True), ("\n# C:\\", True)]
)
def test_a_last_line_that_goes_on_is_not_given_ddflows_guard(repo, end, taken):
    """The shell would read the guard as more words of that command."""
    hook = _hook(repo)
    was = f"#!/bin/sh\n{E.HOOK_MARKER}\necho mine {end}\n"
    hook.write_text(was)
    said = E.install(repo)
    assert ("REFUSED" not in said) is taken and (hook.read_text() != was) is taken
    assert taken or "backslash" in said


def test_another_shell_is_not_asked_for_the_one_a_hook_names(repo, monkeypatch):
    """What dash refuses may be good bash, and the other way round."""
    real = oldhook.which
    monkeypatch.setattr(oldhook, "which", lambda c: None if Path(c).name == "bash" else real(c))
    hook = _hook(repo)
    was = f"#!/bin/bash\nfunction check {{\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\n}}\n"
    hook.write_text(was)
    said = E.uninstall(repo)
    assert "REFUSED" in said and "there is no /bin/bash" in said and hook.read_text() == was


def test_a_comment_that_ends_in_a_backslash_joins_nothing(repo):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n# C:\\\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\n: mine\n: # C:\\\n")
    E.install(repo)
    E.uninstall(repo)
    assert hook.read_text() == "#!/bin/sh\n# C:\\\n: mine\n: # C:\\\n"


@pytest.mark.parametrize("shell", ["ash", "mksh", "yash"])
def test_a_hook_for_any_kind_of_sh_is_checked(repo, shell, monkeypatch):
    real = oldhook.which
    monkeypatch.setattr(
        oldhook, "which", lambda c: real("sh") if Path(c).name == shell else real(c)
    )
    hook = _hook(repo)
    hook.write_text(f"#!/bin/{shell}\nif true; then\n{E.HOOK_MARKER}\n{OLD_LINES[0]}\nfi\n")
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/{shell}\nif true; then\n:\nfi\n"


@pytest.mark.parametrize("names", ["as a line", "in a command"])
def test_a_legacy_hook_that_only_names_the_marker_does_not_count_as_the_check(repo, names):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.PRECOMMIT_HEADER}\nexec pre-commit\n")
    hook.chmod(0o755)
    legacy = hook.with_name("pre-commit.legacy")
    line = (
        E.HOOK_MARKER if names == "as a line" else f"grep -q '{E.HOOK_MARKER}' other && make mine"
    )
    legacy.write_text(f"#!/bin/sh\n{line}\n")
    legacy.chmod(0o755)
    assert bool(E.armed(repo).via) is (names == "as a line")
