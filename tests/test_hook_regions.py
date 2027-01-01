"""Hooks are stamped regions (B-uni-compat-artifacts.4): a git hook, a harness settings
entry and the frozen-files block each say which ddflow wrote them, and an older ddflow
neither downgrades a newer one's nor loses a person's lines or edits."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.adapters import proc
from ddflow.services import claudehooks as CH
from ddflow.services import enforce as E
from ddflow.services import legacy as L
from ddflow.services.adopt import Refused
from ddflow.services.enforce import command_line, oldhook


def _hook(repo: Path, name: str = "pre-commit") -> Path:
    return E.hooks_dir(repo) / name


# -- git hooks ---------------------------------------------------------------------------


def test_an_installed_hook_is_a_stamped_region_that_still_carries_the_old_marker(repo):
    E.install(repo)
    text = _hook(repo).read_text()
    assert text.startswith("#!/bin/sh\n# ddflow:begin hooks/pre-commit ddflow=")
    assert " fmt=1 " in text and text.rstrip().endswith("# ddflow:end hooks/pre-commit")
    assert E.HOOK_MARKER in text, "an older ddflow knows only this line"
    assert E.armed(repo).via == "ddflow"


def test_a_second_install_is_an_update_of_the_same_bytes(repo):
    E.install(repo)
    before = _hook(repo).read_text()
    assert "updated the ddflow pre-commit hook" in E.install(repo)
    assert _hook(repo).read_text() == before


def test_a_hook_written_before_regions_existed_is_ours_and_is_upgraded(repo):
    hook = _hook(repo)
    hook.write_text(f"#!/bin/sh\n{E.HOOK_MARKER}\nexec true\n")
    assert E.armed(repo).via == "ddflow"
    assert "updated the ddflow pre-commit hook" in E.install(repo)
    assert "ddflow:begin hooks/pre-commit" in hook.read_text()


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
    assert text.index("make my-own-check") < text.index("# ddflow:begin hooks/pre-commit")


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
    ran = proc.run([str(hook)], cwd=repo, capture_output=True, text=True)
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


@pytest.mark.parametrize(
    "shebang", ["#!/usr/bin/python3", "#!/no/such/sh", "#!/usr/bin/env -S bash -e"]
)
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


def test_a_hook_that_only_names_the_marker_is_not_said_to_be_removed(repo):
    hook = _hook(repo)
    text = f"#!/bin/sh\ngrep -q '{E.HOOK_MARKER}' other && make mine\n"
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
    E.uninstall(repo)
    assert hook.read_text() == f"#!/bin/sh\nfalse\n{mine}"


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


def test_an_older_ddflow_does_not_downgrade_a_newer_hook(repo):
    E.install(repo)
    hook = _hook(repo)
    text = hook.read_text()
    newer = text.replace(" fmt=1 ", " fmt=99 ", 1).replace("ddflow=", "ddflow=9.9.9 x=", 1)
    hook.write_text(newer)
    msg = E.install(repo)
    assert msg.startswith("REFUSED") and "upgrade ddflow to >= " in msg
    assert hook.read_text() == newer
    assert E.armed(repo).via == "ddflow", "a newer hook still runs the check"


def test_lines_around_the_region_survive_a_refresh_and_an_uninstall(repo):
    E.install(repo)
    hook = _hook(repo)
    hook.write_text(
        hook.read_text().replace("#!/bin/sh\n", "#!/bin/sh\necho mine-before\n", 1)
        + "echo mine-after\n"
    )
    E.install(repo)
    text = hook.read_text()
    assert "echo mine-before" in text and "echo mine-after" in text
    assert "removed the ddflow pre-commit hook" in E.uninstall(repo)
    rest = hook.read_text()
    assert "echo mine-before" in rest and "echo mine-after" in rest
    assert E.HOOK_MARKER not in rest and "ddflow:begin" not in rest


def test_a_hand_edited_hook_is_backed_up_before_it_is_rewritten(repo):
    E.install(repo)
    hook = _hook(repo)
    edited = hook.read_text().replace("exec ", "exec echo edited; exec ", 1)
    assert edited != hook.read_text()
    hook.write_text(edited)
    msg = E.install(repo)
    assert "edited by hand" in msg and ".ddflow/backups/" in msg
    copies = [p for p in (repo / ".ddflow" / "backups").rglob("pre-commit") if p.is_file()]
    assert copies and copies[0].read_text() == edited
    assert "echo edited" not in hook.read_text()


def test_an_unmanaged_hook_is_still_never_clobbered(repo):
    hook = _hook(repo)
    hook.write_text("#!/bin/sh\necho theirs\n")
    assert E.install(repo).startswith("REFUSED")
    assert hook.read_text() == "#!/bin/sh\necho theirs\n"
    assert "not managed by ddflow" in E.uninstall(repo)


def test_a_broken_region_is_refused_not_guessed(repo):
    E.install(repo)
    hook = _hook(repo)
    broken = hook.read_text().replace("# ddflow:end hooks/pre-commit\n", "")
    hook.write_text(broken)
    assert "broken ddflow markers" in E.install(repo)
    assert "broken ddflow markers" in E.uninstall(repo)
    assert hook.read_text() == broken


def test_force_replaces_a_hook_whose_region_is_broken(repo):
    E.install(repo)
    hook = _hook(repo)
    hook.write_text(hook.read_text().replace("# ddflow:end hooks/pre-commit\n", ""))
    assert "installed the ddflow pre-commit hook" in E.install(repo, force=True)
    assert hook.read_text().count("ddflow:end hooks/pre-commit") == 1


def test_bytes_that_are_not_utf8_around_the_region_are_never_rewritten(repo):
    E.install(repo)
    hook = _hook(repo)
    raw = hook.read_bytes() + b"# caf\xe9\n"
    hook.write_bytes(raw)
    assert "not UTF-8" in E.install(repo)
    assert "not UTF-8" in E.uninstall(repo)
    assert hook.read_bytes() == raw
    assert "installed the ddflow pre-commit hook" in E.install(repo, force=True)


def test_a_stray_byte_inside_the_region_goes_with_it_on_uninstall(repo):
    E.install(repo)
    hook = _hook(repo)
    raw = hook.read_bytes().replace(b"Refuses", b"Refus\xffes", 1)
    hook.write_bytes(b"#!/bin/sh\necho mine\n" + raw.split(b"\n", 1)[1])
    assert "removed the ddflow pre-commit hook" in E.uninstall(repo)
    assert hook.read_bytes() == b"#!/bin/sh\necho mine\n"


# -- the harness settings entry ----------------------------------------------------------


def _install_session_hook(repo: Path) -> str:
    return CH.install_spec(repo, CH.spec("claude", "session-start"))


def _entries(repo: Path) -> list[dict]:
    data = json.loads((repo / ".claude" / "settings.json").read_text())
    return [h for g in data["hooks"]["SessionStart"] for h in g["hooks"] if CH._ours(h)]


#: The unstamped line an older ddflow wrote (the per-event subcommand, no region).
_OLD_START = command_line("hooks session-start", refresh="ddflow hooks install --claude")


def test_a_harness_hook_command_is_a_stamped_region_that_still_runs_the_subcommand(repo):
    _install_session_hook(repo)
    (entry,) = _entries(repo)
    cmd = entry["command"]
    assert cmd.startswith("# ddflow:begin hooks/session-start ddflow=")
    assert cmd.rstrip().endswith("# ddflow:end hooks/session-start")
    assert "hooks run session_start --harness claude" in cmd


def test_an_unchanged_harness_hook_is_left_alone(repo):
    _install_session_hook(repo)
    assert "already in" in _install_session_hook(repo)


def test_a_harness_hook_from_before_the_stamp_is_upgraded_keeping_its_other_keys(repo):
    p = repo / ".claude" / "settings.json"
    p.parent.mkdir(parents=True)
    old = {
        "type": "command",
        "command": _OLD_START,
        "timeout": 9,
    }
    p.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [old]}]}}))
    assert "updated the ddflow SessionStart hook" in _install_session_hook(repo)
    (entry,) = _entries(repo)
    assert entry["timeout"] == 9 and "ddflow:begin hooks/session-start" in entry["command"]


def test_a_hand_edited_harness_hook_is_backed_up_before_it_is_rewritten(repo):
    _install_session_hook(repo)
    p = repo / ".claude" / "settings.json"
    data = json.loads(p.read_text())
    hook = data["hooks"]["SessionStart"][0]["hooks"][0]
    hook["command"] = hook["command"].replace(
        "hooks run session_start --harness claude",
        "hooks run session_start --harness claude --mine",
        1,
    )
    p.write_text(json.dumps(data))
    edited = p.read_text()
    assert "edited by hand" in _install_session_hook(repo)
    copies = [c for c in (repo / ".ddflow" / "backups").rglob("settings.json") if c.is_file()]
    assert copies and copies[0].read_text() == edited
    assert "--mine" not in _entries(repo)[0]["command"]


def test_a_harness_hook_with_a_lone_marker_is_refused_not_a_crash(repo):
    p = repo / ".claude" / "settings.json"
    p.parent.mkdir(parents=True)
    cmd = _OLD_START + "\n# ddflow:end hooks/session-start\n"
    p.write_text(
        json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": cmd}]}]}})
    )
    before = p.read_text()
    with pytest.raises(CH.SettingsError, match="region markers"):
        _install_session_hook(repo)
    assert p.read_text() == before


def test_an_older_ddflow_does_not_downgrade_a_newer_harness_hook(repo):
    _install_session_hook(repo)
    p = repo / ".claude" / "settings.json"
    data = json.loads(p.read_text())
    hook = data["hooks"]["SessionStart"][0]["hooks"][0]
    hook["command"] = hook["command"].replace(" fmt=1 ", " fmt=99 ", 1)
    p.write_text(json.dumps(data))
    before = p.read_text()
    with pytest.raises(CH.SettingsError, match="upgrade ddflow to >= "):
        _install_session_hook(repo)
    assert p.read_text() == before


# -- the frozen-files block --------------------------------------------------------------

PRE_COMMIT = "repos:\n  - repo: local\n    hooks:\n      - id: other\n        name: other\n        entry: 'true'\n        language: system\n"


def _freeze(repo: Path, rel: str = "a.md"):
    (repo / rel).write_text("x\n")
    (repo / ".pre-commit-config.yaml").write_text(PRE_COMMIT)
    return L.freeze(repo, [rel])


def test_the_frozen_files_block_is_a_stamped_region_holding_the_old_markers(repo):
    _freeze(repo)
    text = (repo / ".pre-commit-config.yaml").read_text()
    assert "# ddflow:begin onboard/frozen-files ddflow=" in text
    assert text.count(L.HOOK_BEGIN) == 1 and text.count(L.HOOK_END) == 1
    assert text.index("ddflow:begin") < text.index(L.HOOK_BEGIN) < text.index(L.HOOK_END)


def test_a_block_from_before_the_stamp_is_wrapped_not_duplicated(repo):
    _freeze(repo)
    cfg = repo / ".pre-commit-config.yaml"
    text = cfg.read_text()
    legacy = text[text.index(L.HOOK_BEGIN) :]
    legacy = legacy[: legacy.index(L.HOOK_END) + len(L.HOOK_END) + 1]
    cfg.write_text(PRE_COMMIT + legacy)
    L.freeze(repo, ["a.md"])
    now = cfg.read_text()
    assert now.count("ddflow:begin onboard/frozen-files") == 1 and now.count(L.HOOK_BEGIN) == 1


def test_an_older_ddflow_does_not_downgrade_a_newer_frozen_block(repo):
    _freeze(repo)
    cfg = repo / ".pre-commit-config.yaml"
    newer = cfg.read_text().replace(" fmt=1 ", " fmt=99 ", 1)
    cfg.write_text(newer)
    (repo / "b.md").write_text("y\n")
    actions = L.freeze(repo, ["a.md", "b.md"])
    refused = [a for a in actions if isinstance(a, Refused)]
    assert refused and "upgrade ddflow to >= " in refused[0]
    assert cfg.read_text() == newer


def test_a_second_block_outside_the_stamped_region_is_named_as_such(repo):
    _freeze(repo)
    cfg = repo / ".pre-commit-config.yaml"
    text = cfg.read_text()
    legacy = text[text.index(L.HOOK_BEGIN) : text.index(L.HOOK_END) + len(L.HOOK_END) + 1]
    cfg.write_text(text + legacy)
    refused = [a for a in L.freeze(repo, ["a.md"]) if isinstance(a, Refused)]
    assert refused and "outside it" in refused[0] and "stamped frozen-files hook" in refused[0]


def test_a_hand_edited_frozen_block_is_backed_up_first(repo):
    _freeze(repo)
    cfg = repo / ".pre-commit-config.yaml"
    edited = cfg.read_text().replace("language: fail", "language: fail  # mine", 1)
    cfg.write_text(edited)
    actions = L.freeze(repo, ["a.md"])
    assert any("edited by hand" in str(a) for a in actions)
    copies = [
        p for p in (repo / ".ddflow" / "backups").rglob(".pre-commit-config.yaml") if p.is_file()
    ]
    assert copies and copies[0].read_text() == edited


# -- exit codes: a newer ddflow's artifact is a refusal (3), not a failure (1) ---------------


def test_hooks_install_over_a_newer_hook_exits_3(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    E.install(repo)
    hook = _hook(repo)
    hook.write_text(hook.read_text().replace(" fmt=1 ", " fmt=99 ", 1))
    code, out, err = run_cli(repo, "hooks", "install")
    assert code == 3, out + err
    assert "upgrade ddflow to >= " in out + err


def test_hooks_install_claude_over_a_newer_entry_exits_3(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    _install_session_hook(repo)
    p = repo / ".claude" / "settings.json"
    p.write_text(p.read_text().replace(" fmt=1 ", " fmt=99 ", 1))
    code, out, err = run_cli(repo, "hooks", "install", "--claude")
    assert code == 3, out + err
    assert "upgrade ddflow to >= " in out + err


def test_hooks_install_over_a_newer_commit_msg_hook_exits_3(repo):
    from conftest import run_cli

    run_cli(repo, "init")
    E.install(repo)
    hook = _hook(repo, "commit-msg")
    hook.write_text(hook.read_text().replace(" fmt=1 ", " fmt=99 ", 1))
    _hook(repo).unlink()  # pre-commit reinstalls at this level; commit-msg is refused
    code, out, err = run_cli(repo, "hooks", "install")
    assert code == 3, out + err
    assert "upgrade ddflow to >= " in out + err
