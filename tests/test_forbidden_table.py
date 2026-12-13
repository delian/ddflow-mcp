"""The forbidden-command guard, table-driven (Bc69e4cea5c, B8844810c49).

The guard targets an agent's mistakes, not an adversary (D-scope-focus-2026-11 (10)): it
reads the ordinary shapes an agent writes -- a brace group, an if/for/while body, `bash -lc`,
`eval`, `find -exec`, a script piped to `sh` -- as the commands they contain, and leaves
look-alike data alone. Every refuse row was ALLOWED by the guard before the fix (they are
the forms the bug filed, reproduced through `forbidden.check` alone: nothing here runs).
"""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import forbidden as FB

P = ".dd" + "flow"  # the protected path of the default `rm -rf` entry

#: (label, command) -- a forbidden command wrapped in a construct the guard must look into.
#: `{c}` stands for the inner command, once as `pkill worker` and once as `rm -rf <P>`.
WRAPPERS = [
    ("brace group", "{{ {c}; }}"),
    ("brace group, newlines", "{{\n  {c}\n}}"),
    ("nested brace groups", "{{ {{ {c}; }}; }}"),
    ("if/then/fi", "if true; then {c}; fi"),
    ("if on one line after test", "if [ -d x ]; then echo y; else {c}; fi"),
    ("elif branch", "if false; then echo a; elif true; then {c}; fi"),
    ("if condition", "if {c}; then echo done; fi"),
    ("for/do/done", "for i in 1 2; do {c}; done"),
    ("while/do/done", "while true; do {c}; done"),
    ("until/do/done", "until false; do {c}; done"),
    ("negation", "! {c}"),
    ("time keyword with a group", "time {{ {c}; }}"),
    ("function definition", "f() {{ {c}; }}; f"),
    ("function keyword", "function f {{ {c}; }}"),
    ("after a list operator", "cd /tmp && {{ {c}; }}"),
    ("bash -lc", "bash -lc '{c}'"),
    ("sh -ec", "sh -ec '{c}'"),
    ("bash -c with a group inside", "bash -c '{{ {c}; }}'"),
    ("eval quoted", "eval '{c}'"),
    ("eval unquoted", "eval {c}"),
    ("eval of a brace group", "eval '{{ {c}; }}'"),
    ("find -exec", "find . -name x -exec {c} \\;"),
    ("find -execdir", "find . -execdir {c} \\;"),
    ("find -exec plus", "find . -exec {c} +"),
    ("a later find action", "find . -exec echo scan {{}} \\; -exec {c} \\;"),
    ("find -exec sh -c", "find . -exec sh -c '{c}' _ {{}} \\;"),
    ("a command after a here-doc", "cat <<XX > /dev/null\ndata\nXX\n{c}"),
    ("find -ok", "find . -ok {c} \\;"),
    ("echo piped to sh", "echo '{c}' | sh"),
    ("echo unquoted piped to bash", "echo {c} | bash"),
    ("echo piped to sh -s", "echo '{c}' | sh -s"),
    ("echo piped to bash -o", "echo '{c}' | bash -o pipefail"),
    ("echo piped to sudo bash", "echo '{c}' | sudo bash"),
    ("printf piped to sh", "printf '%s\\n' '{c}' | sh"),
    ("a here-string to sh", "sh <<< '{c}'"),
    ("a here-doc to bash", "bash <<XX\n{c}\nXX"),
    ("a here-doc piped to sh", "cat <<XX | sh\n{c}\nXX"),
    ("several here-docs on a shell line", "sh <<A <<B\n{c}\nA\necho harmless\nB"),
    ("a shell stage and an unrelated here-doc", "sh <<A; grep sh <<B\n{c}\nA\nharmless\nB"),
    ("a here-doc to sh -s", "sh -s <<'XX'\necho first\n{c}\nXX"),
    ("setsid", "setsid {c}"),
    ("ionice", "ionice -c3 {c}"),
    ("plain command (control)", "{c}"),
    ("backticks (already refused)", "`{c}`"),
    ("a substitution (already refused)", "echo $({c})"),
]

INNER = [
    ("pkill", "pkill worker"),
    ("the event log", f"rm -rf {P}"),
]


def _check(cmd: str, env: dict | None = None):
    return FB.check(cmd, Config(), env=env or {}, cwd="/tmp")


def _cases():
    for label, tmpl in WRAPPERS:
        for what, inner in INNER:
            yield pytest.param(
                tmpl.replace("{c}", inner).replace("{{", "{").replace("}}", "}"),
                id=f"{label} / {what}",
            )


@pytest.mark.parametrize("cmd", list(_cases()))
def test_a_forbidden_command_inside_a_construct_is_refused(cmd):
    refusal = _check(cmd)
    assert refusal is not None, f"allowed: {cmd!r}"


@pytest.mark.parametrize(
    "cmd",
    [
        "git rm -r --cached x",
        "git rm -r --cached " + P,
        "find . -name '*.pyc'",
        "find . -name '*.tmp' -print",
        "find . -name x -exec echo {} \\;",
        "find . -name x -exec grep -l y {} +",
        "echo 'rm -rf' > notes.txt",
        f"echo 'rm -rf {P}' > notes.txt",
        "echo pkill",
        "echo 'pkill worker' | cat",
        "echo hi | sh",
        "echo 'echo hi' | bash -s",
        "cat script.sh | sh",
        "if true; then echo hi; fi",
        "for f in a b; do echo $f; done",
        "while read l; do echo $l; done < in.txt",
        "{ echo a; echo b; } > out.txt",
        "f() { echo hi; }; f",
        "eval echo hi",
        'eval "$(ssh-agent)"',
        "bash -c 'echo then pkill'",
        "bash -lc 'echo hi'",
        "git commit -m '{ pkill x; }'",
        'echo "then pkill x"',
        "grep -rn pkill ddflow",
        "grep -rn 'rm -rf " + P + "' docs",
        "bash <<EOF\necho hi\nEOF",
        "grep -w sh <<EOF\npkill worker\nEOF",
        "cat <<EOF\npkill worker\nEOF",
        "cat <<EOF > notes.txt\n" + f"rm -rf {P}\nEOF",
        "sh <<< 'echo hi'",
        "time ls",
        "! test -d x",
        "ls " + P,
        "rm -rf build",
    ],
)
def test_look_alike_data_and_ordinary_commands_pass(cmd):
    assert _check(cmd) is None, f"refused: {cmd!r}"


def test_the_refusal_shows_the_command_that_matched_not_the_whole_line():
    r = _check("if true; then pkill worker; fi")
    assert r is not None
    assert r.entry == "pkill"
    assert r.command == "pkill worker"  # the matched command, not `if true`


def test_a_piped_script_refusal_names_the_script_command():
    r = _check("echo 'pkill worker' | sh")
    assert r is not None and r.command == "pkill worker"


def test_the_allow_environment_still_lifts_an_entry_inside_a_construct():
    assert _check("{ pkill worker; }", {FB.ENV_ALLOW: "pkill"}) is None
    assert _check("eval 'pkill worker'", {FB.ENV_ALLOW: "all"}) is None


def test_an_allowed_command_entry_still_wins_inside_a_construct():
    cfg = Config()
    ok = "{ ddflow review X --force --reason 'why'; }"
    assert FB.check(ok, cfg, env={}, cwd="/tmp") is None


def test_a_deep_chain_of_constructs_is_bounded_and_still_found():
    cmd = "pkill worker"
    for _ in range(12):
        cmd = "{ " + cmd + "; }"
    assert _check(cmd) is not None
    cmd = "pkill worker"
    for _ in range(6):
        cmd = "eval '" + cmd.replace("'", "'\\''") + "'"
    assert _check(cmd) is not None


def test_cd_into_ddflow_then_relative_recursive_rm_is_refused(tmp_path):
    repo = tmp_path / "repo"
    cwd = repo / ".ddflow"
    cwd.mkdir(parents=True)
    cmd = "cd " + str(cwd) + " && rm -rf ."
    r = FB.check(cmd, Config(), env={}, cwd=str(repo))
    assert r is not None
    assert r.path_guard


def test_cd_options_and_unreadable_cd_targets_keep_the_path_guard_exact(tmp_path):
    repo = tmp_path / "repo"
    cwd = repo / ".ddflow"
    cwd.mkdir(parents=True)
    for opt in ("-P ", "-L ", "-- "):
        r = FB.check("cd " + opt + str(cwd) + " && rm -rf .", Config(), env={}, cwd=str(repo))
        assert r is not None and r.path_guard, opt
    lane = cwd / "local" / "tmp" / "lane"
    lane.mkdir(parents=True)
    # a variable operand or an unreadable cd is never anchored under the lane directory
    assert FB.check('rm -rf "$OUT"', Config(), env={}, cwd=str(lane)) is None
    assert FB.check('cd "$WT" && rm -rf build', Config(), env={}, cwd=str(lane)) is None


def test_a_relative_cd_after_an_unreadable_cd_is_not_anchored_to_a_stale_directory(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".ddflow" / "local").mkdir(parents=True)
    cmd = 'cd "$D" && cd local && rm -rf tmp'
    assert FB.check(cmd, Config(), env={}, cwd=str(tmp_path)) is None
    absolute = "cd " + str(repo / ".ddflow") + " && rm -rf ."
    assert FB.check(absolute, Config(), env={}, cwd=str(tmp_path)) is not None


def test_b9eba9b5c33_a_lane_worktree_is_ordinary_code_not_the_protected_directory(tmp_path):
    tree = tmp_path / "repo" / ".ddflow" / "worktrees" / "item"
    tree.mkdir(parents=True)
    for cmd in (
        "mv a.py b.py",
        "find . -name '*.pyc' -delete",
        "truncate -s 0 log.txt",
        "unlink old.txt",
        "cd " + str(tree) + " && mv a.py b.py",
    ):
        assert FB.check(cmd, Config(), env={}, cwd=str(tree)) is None, cmd
    # a climb out of the tree into the primary's log stays protected
    for cmd in ("cd ../.. && rm -rf events", "mv ../../events gone"):
        r = FB.check(cmd, Config(), env={}, cwd=str(tree))
        assert r is not None and r.path_guard, cmd


def test_b9eba9b5c33_each_rm_is_read_where_the_shell_then_stands(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True)
    inside = str(repo / ".ddflow")
    for word in ("cd", "pushd", "builtin cd", "command cd"):
        cmd = f"{word} {inside} && rm -rf events && cd /tmp"
        r = FB.check(cmd, Config(), env={}, cwd=str(repo))
        assert r is not None and r.path_guard, word
    # where popd or pushd +1 lands cannot be read from the words
    for cmd in (
        f"cd {inside} && popd && rm -rf events",
        f"cd {inside} && pushd +1 && rm -rf events",
    ):
        assert FB.check(cmd, Config(), env={}, cwd=str(repo)) is None, cmd
