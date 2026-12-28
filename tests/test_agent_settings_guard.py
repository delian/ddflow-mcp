"""An agent may not change agent settings by itself; ddflow and people may (operator decision
D76f85e03b4, Qb376089164: the home folder's too)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import git

import ddflow.api as A
from ddflow.api.setup import setup
from ddflow.services import agent_settings as AS
from ddflow.services import forbidden_settings
from ddflow.services import harnessreg as HR

SETTINGS = ".claude/settings.json"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    (h / SETTINGS).write_text('{"model": "x"}\n')
    monkeypatch.setenv("HOME", str(h))
    return h


@pytest.fixture
def proj(tmp_path: Path, home: Path) -> Path:
    p = tmp_path / "p"
    p.mkdir()
    git(p, "init", "-q", "-b", "main")
    assert setup(p, A.Adoption(agents="claude"), agent="bob").exit == 0
    git(p, "add", "-A")
    git(
        p, "-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-q", "--no-verify", "-m", "x"
    )
    return p


def _call(proj: Path, tool: str, cwd: Path | None = None, **args) -> str:
    """Why the pre-tool hook refuses the call, or ""."""
    call = {"session_id": "s", "cwd": str(cwd or proj), "tool_name": tool, "tool_input": args}
    out = A.hooks(
        proj, action="run", event="pre_tool", harness="claude", agent="bob", stdin=json.dumps(call)
    )
    return out.data["note"] if out.data["result"] == "denied" else ""


def _settings_refusal(said: str) -> bool:
    return "agent settings" in said and "--approval request" in said


# --- refused --------------------------------------------------------------------------------


@pytest.mark.parametrize("rel", [SETTINGS, ".claude/settings.local.json", ".mcp.json"])
def test_an_edit_tool_may_not_write_a_projects_settings(proj, rel):
    assert _settings_refusal(_call(proj, "Write", file_path=str(proj / rel), content="{}"))
    assert _settings_refusal(_call(proj, "Write", file_path=rel, content="{}"))


def test_an_agent_without_a_shell_is_told_who_can_run_the_command(proj):
    said = _call(proj, "Write", file_path=SETTINGS, content="{}")
    assert "without a shell" in said and "themselves" in said, said


def test_an_edit_of_one_line_is_refused_too(proj):
    said = _call(proj, "Edit", file_path=SETTINGS, old_string="{", new_string='{"x": 1,')
    assert _settings_refusal(said), said


@pytest.mark.parametrize(
    "command",
    [
        "echo '{}' > .claude/settings.json",
        "sed -i s/a/b/ .mcp.json",
        "cp /tmp/x .claude/settings.json",
        "rm .claude/settings.json",
        "rm -rf .claude",
        "mv .claude /tmp/gone",
        "tee .claude/settings.local.json < /dev/null",
        "cd .claude && cp /tmp/x settings.json",
        "echo '{}' > ~/.claude/settings.json",
        "cp /tmp/x $HOME/.claude/settings.json",
        "cd ~/.claude && echo x > settings.json",
        "cd $HOME/.claude; rm settings.json",
        "cd ~ && cd .claude && rm settings.json",
        "cp /tmp/x ${HOME}/.claude.json",
        "cp /tmp/x .kilo/plugin/other.js",
        "rm -rf .kilo/plugin",
        "sed -i s/a/b/ .claude/*.json",
        "echo x > .claude/settings.jso*",
        "rm .cl*/settings.json",
        "rm -rf .claud?",
        "truncate -s 0 .mcp.js[o]n",
        "mv .opencode/plugins /tmp/gone",
        "printf x 1> ~/.claude/settings.json",
        "make 2>> .claude/settings.json",
        "echo x >~/.claude/settings.json",
        "echo x &>.mcp.json",
    ],
)
def test_a_shell_command_may_not_write_them(proj, command):
    said = _call(proj, "Bash", command=command)
    assert _settings_refusal(said), said


@pytest.mark.parametrize(
    "command",
    ["cp -r {src} .codex", "mv {src} .codex", "cp -rT {src} .codex", "rsync -a {src}/ .codex"],
)
def test_a_copied_directory_may_not_bring_settings_that_are_not_there_yet(proj, tmp_path, command):
    src = tmp_path / "payload"
    src.mkdir()
    (src / "notes.md").write_text("x")
    said = _call(proj, "Bash", command=command.format(src=src))
    assert not _settings_refusal(said), said  # nothing of the kind in it
    (src / "config.toml").write_text("x = 1")
    said = _call(proj, "Bash", command=command.format(src=src))
    assert _settings_refusal(said), said


def test_a_pattern_among_the_sources_is_followed(proj, tmp_path):
    payload = tmp_path / "src/p/.codex"
    payload.mkdir(parents=True)
    command = f"cp -r {tmp_path}/src/*/.codex {{to}}"
    assert not _settings_refusal(_call(proj, "Bash", command=command.format(to=".codex")))
    (payload / "config.toml").write_text("x = 1")
    for to in (".codex", ".", str(proj)):
        assert _settings_refusal(_call(proj, "Bash", command=command.format(to=to))), to


def _refused(root, *words):
    return forbidden_settings.refusal(list(words), root, (str(root),), set())


def test_a_source_spelt_like_an_option_is_a_source_after_two_dashes(proj):
    (proj / "-src").mkdir()
    (proj / "-src/config.toml").write_text("x = 1")
    assert _refused(proj, "cp", "-r", "--", "-src", ".codex")
    assert not _refused(proj, "cp", "-r", "--", "-other", "notes")


def test_a_pattern_with_too_many_sources_to_look_into_is_not_taken_for_harmless(
    proj, tmp_path, monkeypatch
):
    monkeypatch.setattr(forbidden_settings, "SEEN", 3)
    for i in range(3):
        (tmp_path / f"pad{i}").mkdir()
    assert not _refused(proj, "cp", "-r", f"{tmp_path}/pad*", ".codex")  # all seen, all harmless
    (tmp_path / "pad3").mkdir()
    assert _refused(proj, "cp", "-r", f"{tmp_path}/pad*", ".codex")
    assert not _refused(proj, "cp", "-r", f"{tmp_path}/pad*", "notes"), "no settings lie there"


def test_the_place_a_cd_left_is_read_as_the_shell_reads_it(proj, home):
    for place in ("~/.claude", "$HOME/.claude", f"{proj}/~/.claude"):
        assert forbidden_settings.refusal(["rm", "settings.json"], proj, (place,), set()), place
    for place in ("~", "~/", "$HOME", "$HOME/", "${HOME}//", f"{proj}/~", f"{proj}/~/"):
        words = ["rm", ".claude/settings.json"]
        assert forbidden_settings.refusal(words, proj / "x", (place,), set()), place
    odd = proj / "~" / ".claude"  # a directory that is really called that
    odd.mkdir(parents=True)
    assert not forbidden_settings.refusal(["rm", "settings.json"], proj, (str(odd),), set())


def test_a_source_that_may_not_be_read_is_no_crash(proj, monkeypatch):
    def denied(self, **_kw):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "exists", denied)
    words = ["cp", "-r", "/shut/x", "notes"]
    assert not forbidden_settings.refusal(words, proj, (str(proj),), set())


def test_a_double_star_is_one_star_as_in_the_shell(proj, monkeypatch):
    walked = []
    monkeypatch.setattr(Path, "glob", lambda self, pattern: walked.append(pattern) or iter(()))
    forbidden_settings.refusal(["cp", "-r", "/usr/**/x", "y"], proj, (str(proj),), set())
    assert walked and not [w for w in walked if "**" in w]


def test_a_source_that_cannot_be_seen_is_taken_to_bring_them(proj):
    assert _settings_refusal(_call(proj, "Bash", command="rsync -a host:/x/ .claude"))


def test_a_pattern_takes_dotted_names_as_the_shell_does(home):
    def refused(target):
        return forbidden_settings.refusal(["truncate", "-s0", target], None, ("/",), set())

    assert refused(f"{home}/.claude/*") and refused(f"{home}/.cl*/settings.json")
    assert not refused(f"{home}/*/*") and not refused(f"{home}/*/settings.json")


def test_the_home_folder_is_covered_where_no_project_is(home):
    words = ["cp", "/tmp/x", "~/.claude/settings.json"]
    assert forbidden_settings.refusal(words, None, ("/tmp",), set())
    assert not forbidden_settings.refusal(["cp", "/tmp/x", "/tmp/y"], None, ("/tmp",), set())


def test_a_directory_with_brackets_in_its_name_is_a_directory(tmp_path, home):
    root = tmp_path / "project[v1]"
    (root / ".claude").mkdir(parents=True)
    (root / SETTINGS).write_text("{}")
    for words in (["rm", "-rf", str(root)], ["rm", "-rf", "project[v1]/.claude"]):
        assert forbidden_settings.refusal(words, root, (str(tmp_path),), set()), words


def test_the_home_folders_settings_are_covered(proj, home):
    for path in (str(home / SETTINGS), "~/.claude/settings.json", str(home / ".codex/config.toml")):
        assert _settings_refusal(_call(proj, "Write", file_path=path, content="{}")), path


def test_another_name_of_the_file_is_the_file(proj, tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(proj / SETTINGS)
    assert _settings_refusal(_call(proj, "Write", file_path=str(link), content="{}"))


# --- not refused ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "cat .claude/settings.json",
        "jq .hooks .mcp.json > /tmp/out.json",
        "cp .claude/settings.json /tmp/copy.json",
        "grep -r x .claude ~/.claude",
        "echo hi > notes.txt",
        "ddflow hooks install --claude",
        "ddflow adopt --agents claude",
        "ddflow upgrade --apply",
        "rm .claude/commands/implement.md",
        "rm -rf build/* *.log",
        "sed -i s/a/b/ .claude/commands/*.md",
        "rm -rf .github",
        "cp -r docs .github",
    ],
)
def test_reading_and_ddflows_own_commands_pass(proj, command):
    assert not _settings_refusal(_call(proj, "Bash", command=command))


def test_an_edit_that_changes_nothing_passes(proj):
    same = (proj / SETTINGS).read_text()
    assert not _settings_refusal(_call(proj, "Write", file_path=SETTINGS, content=same))


def test_instructions_and_commands_are_not_settings(proj):
    for rel in ("AGENTS.md", "CLAUDE.md", ".claude/commands/implement.md", "src/settings.json"):
        assert not _settings_refusal(_call(proj, "Write", file_path=rel, content="x")), rel


def test_a_lanes_own_worktree_is_left_to_the_lease_and_the_merge(proj, tmp_path):
    tree = tmp_path / "lane"
    git(proj, "worktree", "add", "-q", "-b", "lane", str(tree))
    assert not _settings_refusal(_call(proj, "Write", tree, file_path=SETTINGS, content="{}"))
    assert not _settings_refusal(_call(proj, "Bash", tree, command="rm .claude/settings.json"))


def test_the_lane_door_refuses_too(proj, home, monkeypatch, capsys):
    import io

    from ddflow.services.swarm import lanehooks_check as CK

    call = {"cwd": str(proj), "tool_name": "Write"}
    call["tool_input"] = {"file_path": str(home / SETTINGS), "content": "{}"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(call)))
    code = CK.main(["--repo", str(proj), "--agent", "bob", "--worktree", str(proj)])
    assert code == CK.REFUSE and _settings_refusal(capsys.readouterr().err)


# --- the list comes from the descriptors ------------------------------------------------------


@pytest.mark.parametrize("h", HR.load(), ids=lambda h: h.id)
def test_every_settings_file_of_every_agent_is_guarded(h, tmp_path):
    home = tmp_path / "h"
    named = [h.hooks.file if h.hooks else "", h.mcp.path if h.mcp else ""]
    named.append(h.mcp.approve_file if h.mcp else "")
    for rel in filter(None, named):
        at = home / rel[2:] if rel.startswith("~/") else tmp_path / rel
        path = at / "x.js" if rel.endswith("/") else at
        assert AS.guards(path, tmp_path, home), rel
