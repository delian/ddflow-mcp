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


#: A checkout that need not exist: the guard reads words. (A real `tmp_path` may itself lie
#: under a `.ddflow`, which changes what every path under it means.)
REPO = "/srv/repo"
INSIDE = REPO + "/.ddflow"
LANE = INSIDE + "/worktrees/item"


def _from(cmd: str, cwd: str = REPO):
    return FB.check(cmd, Config(), env={}, cwd=cwd)


def _path_refused(cmd: str, cwd: str = REPO) -> bool:
    r = _from(cmd, cwd)
    return r is not None and r.path_guard


@pytest.mark.parametrize(
    "cmd",
    [
        f"cd {INSIDE} && rm -rf .",
        f"cd -P {INSIDE} && rm -rf .",
        f"cd -LP {INSIDE} && rm -rf events",
        f"cd -- {INSIDE} && rm -rf .",
        f"pushd {INSIDE} && rm -rf events",
        f"builtin cd {INSIDE} && rm -rf events",
        f"command cd {INSIDE} && rm -rf events",
        "cd .ddflow && popd; rm -rf events",
        "cd .ddflow && pushd /tmp && popd && rm -rf events",
        "cd .ddflow && pushd +1 && rm -rf events",
        "cd .ddflow; true || cd /tmp; rm -rf events",
        "cd .ddflow && bash -c 'rm -rf events' && cd /tmp",
        "cd .ddflow && rm -rf events && cd /tmp",
        'cd "$D" && cd .ddflow && rm -rf events',
        "cd .ddflow && git clean -fdx .",
        "cd '.ddflow/a~1' && rm -rf ../events",
        "cd .ddflow && mv events /tmp/x",
        "cd a || cd b; cd .ddflow; rm -rf events",
        "cd .ddflow && cd +tmp && rm -rf ../events",
        "cd .ddflow/local/lane; (cd /srv/repo/.ddflow/local); cd ../../events; rm -f shard.jsonl",
        "cd .ddflow && rm events -rf",
        "cd -- -x/../.ddflow && rm -rf events",
        "cd .ddflow && shred -- -n events/shard.jsonl",
        "cd a && cd b && cd c && cd d && cd e && cd f && cd g && cd /srv/repo/.ddflow && rm -rf events",
        "; ".join(f"cd /tmp/d{n}" for n in range(80)) + f"; cd {INSIDE}; rm -rf events",
    ],
)
def test_b9eba9b5c33_a_relative_removal_after_a_move_into_ddflow_is_refused(cmd):
    assert _path_refused(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        'rm -rf "$OUT"',
        'cd "$WT" && rm -rf build',
        'cd "$D" && cd local && rm -rf tmp',
        "/bin/cd .ddflow && rm -rf events",
        "cd .ddflow/local && truncate -s 0 /tmp/log",
        "cd .ddflow/local && shred -n 3 /tmp/log",
        "cd .ddflow && rm -rf local/tmp/x",
        "mv a b; cd .ddflow/local/tmp/x",
        "pushd -n .ddflow; rm -rf events",
        "cd .ddflow/local && shred -un 3 /tmp/log",
    ],
)
def test_b9eba9b5c33_what_is_not_the_log_stays_allowed(cmd):
    assert _from(cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "mv a.py b.py",
        "find . -name '*.pyc' -delete",
        "truncate -s 0 log.txt",
        "unlink old.txt",
        f"cd {LANE} && mv a.py b.py",
    ],
)
def test_b9eba9b5c33_a_lane_worktree_is_ordinary_code(cmd):
    assert _from(cmd, LANE) is None


@pytest.mark.parametrize(
    "cmd",
    ["cd ../.. && rm -rf events", "mv ../../events gone", "rm .ddflow/events/shard.jsonl"],
)
def test_b9eba9b5c33_a_lane_cannot_reach_a_log_by_a_relative_path(cmd):
    assert _path_refused(cmd, LANE)


def test_b9eba9b5c33_a_configured_cd_entry_still_refuses():
    cfg = Config()
    cfg.hooks.forbidden_commands = ["cd /primary"]
    assert FB.check("cd /primary", cfg, env={}, cwd=REPO) is not None


@pytest.mark.parametrize(
    "cmd",
    [
        f"eval 'cd {P}'; rm -rf events",
        f"sh -c 'cd {P}'; rm -rf events",
        f"echo $(cd {P}); rm -rf events",
    ],
)
def test_b9eba9b5c33_a_move_inside_a_derived_command_is_read_before_the_line(cmd):
    assert _path_refused(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "cd .ddflow/local && mv -S .bak /tmp/a /tmp/b",
        "cd .ddflow/local && mv --suffix .bak /tmp/a /tmp/b",
        "cd .ddflow/local && shred --random-source seed /tmp/log",
        "cd .ddflow/local && truncate -r ref /tmp/log",
        "cd .ddflow && git clean -fd -e build /tmp/x",
    ],
)
def test_b9eba9b5c33_an_option_value_is_not_a_path(cmd):
    assert _from(cmd) is None


def test_b9eba9b5c33_an_attached_option_value_does_not_hide_the_next_path():
    assert _path_refused(f"cd {P}/local && git clean -fd -ebuildcache ../events")


@pytest.mark.parametrize("cmd", ["rm -rf ../../events", "mv ../../events /tmp/x"])
def test_b9eba9b5c33_past_the_cap_a_climbing_operand_is_refused(cmd):
    moves = "; ".join(f"cd /tmp/d{n}" for n in range(63))
    assert _path_refused(f"{moves}; cd {INSIDE}/local/lane; {cmd}")


def test_b9eba9b5c33_pushd_n_after_the_double_dash_is_a_directory_name():
    assert _path_refused(f"cd {P} && pushd -- -n && rm -rf ../events")


@pytest.mark.parametrize("cmd", ["find -delete", "find -L -name '*.json' -delete"])
def test_b9eba9b5c33_a_find_with_no_start_path_starts_where_the_line_moved(cmd):
    assert _path_refused(f"cd {P}/events && {cmd}")
    assert _from(cmd) is None


@pytest.mark.parametrize("wrapper", ["env", "sudo", "nohup", "timeout 5"])
def test_b9eba9b5c33_a_cd_run_by_another_program_does_not_move_the_shell(wrapper):
    assert _from(f"{wrapper} cd {P}; mv a b") is None
    assert _path_refused(f"command cd {P}; mv events b")


@pytest.mark.parametrize(
    "flag", ["--target-directory=.", "--target=.", "-t.", "-ft.", "-t .", "--target-directory ."]
)
def test_b9eba9b5c33_an_mv_target_written_in_the_option_is_resolved(flag):
    assert _path_refused(f"cd {P}/events && mv /tmp/s.jsonl {flag}")
    assert _from(f"cd /tmp && mv /tmp/s.jsonl {flag}") is None


@pytest.mark.parametrize("cmd", ["git clean -fd", "git clean -fdx -e local", "git clean -f --"])
def test_b9eba9b5c33_a_clean_with_no_path_cleans_where_the_line_moved(cmd):
    assert _path_refused(f"cd ../../events && {cmd}", LANE)
    assert _from(cmd, LANE) is None
    assert _from(f"cd {P}/events && git clean -n") is None


@pytest.mark.parametrize(
    "cmd",
    [
        f"cd /tmp && mv -S {P} /tmp/a /tmp/b",
        f"cd /tmp && truncate --reference {P} /tmp/log",
    ],
)
def test_b9eba9b5c33_a_value_spelt_like_the_log_is_not_a_path(cmd):
    assert _from(cmd) is None
    assert _path_refused(f"cd /tmp && mv -S .bak {P} /tmp/b")


def test_b9eba9b5c33_a_value_is_not_read_as_the_next_option():
    assert _path_refused(f"cd {P} && mv -S -S events /tmp/gone")


@pytest.mark.parametrize("where", [f"{P}/local/tmp/x", f"{P}/worktrees/item"])
def test_b9eba9b5c33_a_bare_clean_of_scratch_stays_allowed(where):
    assert _from("git clean -fd", f"{REPO}/{where}") is None


@pytest.mark.parametrize(
    "cmd",
    [
        f"truncate --reference={P}/local/ref /tmp/log",
        f"shred --random-source={P}/local/seed /tmp/log",
        f"mv --suffix={P} /tmp/a /tmp/b",
    ],
)
def test_b9eba9b5c33_a_value_in_the_option_word_is_not_a_path(cmd):
    assert _from(cmd) is None
    assert _path_refused(f"mv --target-directory={P} /tmp/a")


def test_b9eba9b5c33_a_scoped_clean_of_scratch_stays_allowed():
    scratch = f"{INSIDE}/local/tmp/x"
    assert _from("git clean -fd .", scratch) is None
    assert _from("git clean -fd build", scratch) is None
    assert _path_refused("git clean -fd ../../../events", scratch)


@pytest.mark.parametrize(
    "cmd",
    [
        f"cd {P}/events && rm -f shard.jsonl",
        f"cd {P}/events && git clean -fd",
        f"cd {P} && git clean -fd .",
        f"cd {P} && rm -rf events",
        f"rm -f {P}/events/shard.jsonl",
    ],
)
def test_b9eba9b5c33_a_lanes_own_log_is_protected_after_a_move(cmd):
    assert _path_refused(cmd, LANE)
