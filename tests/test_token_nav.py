"""scripts/token_nav.py: what a tool call looks at (NAV-baseline). What it costs is in test_token_report.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "token_nav.py"
spec = importlib.util.spec_from_file_location("token_nav_alone", SCRIPT)
TN = importlib.util.module_from_spec(spec)
sys.modules["token_nav_alone"] = TN
spec.loader.exec_module(TN)


@pytest.mark.parametrize(
    "command, kind",
    [
        ("grep -n foo ddflow/a.py", "code"),
        ("cd /x && sed -n 1,20p ddflow/a.py | head -5", "code"),
        ("git -C /x show abc:ddflow/a.py", "code"),
        ("ls ddflow; find . -name '*.py'", "code"),
        ("timeout 20 rg 'a|b; c' src", "code"),
        ("for f in a.py b.py; do cat $f; done", "code"),
        ("cat docs/guide/ci.md", "docs"),
        ("tail -5 /tmp/run/x.output", "output"),
        # what lies in any folder `tmp` is no source and no document
        ("cat /tmp/notes.txt", "output"),
        ("cat /x/tmp/run/notes.md", "output"),
        ("cat src/tmpl/a.py mytmp/b.py", "code"),
        ("grep FAILED .ddflow/local/jobs/a.log", "output"),
        ("grep -n foo a.py 2>&1 | head -3", "code"),
        ("command ls src; env X=1 cat a.py >&2", "code"),
        ("n=$(wc -l $(git ls-files)) ; cat a.py || exit 1", "code"),
        ("timeout -s KILL 5 cat a.py", "code"),
        ("timeout --foreground 5 cat a.py", "code"),
        ("git --no-pager -C /x show abc:a.py", "code"),
        ("git grep needle -- docs/a.md", "docs"),
        ("cat<a.py", "code"),
        ("# first look\nls src\n  # then\ncat a.py", "code"),
        ("cat a.py 2>/dev/null >&1 | sort | uniq -c", "code"),
        ("grep -n 'a > b' a.py", "code"),
        ("cat <<'EOF-1'\ncat a.py\nEOF-1", ""),
        # what does something else as well is mixed, and what only does something else is none
        ("mkdir -p d && cat a.py", "mixed"),
        ("cat a.py; rm a.py", "mixed"),
        ("source v/bin/activate && cat a.py", "mixed"),
        ("cat a.py > b.py", ""),
        ("git show HEAD:a.py > /tmp/a.py", ""),
        ("cat a.py 2>err", "mixed"),
        ("cat a.sh | sh", "mixed"),
        ("grep -rl x src | xargs sed -i s/x/y/", "mixed"),
        ("cat a.py | tee b.py", "mixed"),
        ("cat a.py | sort -o b.py", "mixed"),
        ("cat a.py | /usr/bin/grep x", "code"),
        ("cat a.py > 1", ""),
        ("(cat a.py; cat b.py) > out", ""),
        ("<a.py cat", "code"),
        ("cat a.py # > out", "code"),
        ("grep '# x' a.py", "code"),
        ("timeout -vk 5 10 cat a.py", "code"),
        ("git grep -n TODO", "code"),
        ("git --git-dir /r/.git show abc:a.py", "code"),
        ("git grep -e needle -e b.py -- README.md", "docs"),
        ("grep -A 3 needle README.md", "docs"),
        ("echo x | grep -A 3 needle", ""),
        ("head -n 20", ""),
        ('x=$(cat a.py); echo "$x"', "mixed"),
        ("git show --output=p.diff abc:a.py", ""),
        ("grep ';' a.py", "code"),
        ("grep '>' a.py | head", "code"),
        ('grep "it\'s" a.py # > out', "code"),
        ("cat 'a\"b.py' # ; rm x", "code"),
        ("cat a.py;# note", "code"),
        ("cat a.py \\\n | head", "code"),
        ("cat a.py >/dev/null", ""),
        ("cat a.py 2>/dev/null", "code"),
        ("cat a.py &>/dev/null", ""),
        ("cat a.py 2 > out", ""),
        ("0<a.py cat", "code"),
        ("cat a.py; > out", "mixed"),
        ("cat a.py | (grep x) > out", ""),
        ("x=$(cat a.py); echo x", ""),
        ('x=$(cat a.py); x=1; echo "$x"', ""),
        ("echo $x; x=$(cat a.py)", ""),
        ("grep -n 123 README.md", "docs"),
        ("grep --regexp=x README.md", "docs"),
        ("grep -ex README.md", "docs"),
        ("sed -n p e.py", "code"),
        ("sed -bi s/x/y/ a.py", ""),
        ("sed -e 'w out.txt' a.py", "mixed"),
        ("sed -- 'w out.txt' a.py", "mixed"),
        ("sed 's/.*/id/e' a.py", "mixed"),
        ("sed '1e id' a.py", "mixed"),
        ("sed '/x/e uname' a.py", "mixed"),
        ("sed 's/x/e y/' a.py", "code"),
        ("cat <>a.py", "code"),
        ("cat a.py 1<>out", ""),
        ("cat a.py >&-", ""),
        ("cat a.py 1>&-", ""),
        ("cat a.py 2>&-", "code"),
        ("cat a.py; echo x >&-", "code"),
        ("grep -nefoo a.py", "code"),
        ("grep -anefoo a.py", "code"),
        ("grep -drecurse foo README.md", "docs"),
        # `<>` makes a file that is not there, unless it is the one that is shown
        ("cat a.py <> new.py", "mixed"),
        ("grep x <>a.py", "code"),
        ("echo x <> new.py; cat a.py", "mixed"),
        ("cat a.py | head <> new.py", "mixed"),
        # only what is a command of sed counts, not its words in a pattern or a text
        ("sed 's/;e/x/' a.py", "code"),
        ("sed 's/x/w and y/' a.py", "code"),
        ("sed '/;e x/p' a.py", "code"),
        ("sed 's|a;w b|c|g;s/x/;e/' a.py", "code"),
        ("sed 'y/we/ab/' a.py", "code"),
        ("sed '1a we said' a.py", "code"),
        ("sed -n '/a/,/b/{=;p}' a.py", "code"),
        ("sed -n '\\,w x,p' a.py", "code"),
        ('sed -n "${first},$end p" a.py', "code"),
        ("sed -f edit.sed a.py", "code"),
        ("sed --file=edit.sed a.py", "code"),
        ("ls <> new.py", "mixed"),
        ("sed -n '1,5p;6q' a.py", "code"),
        ("sed 's/a' a.py", "code"),
        ("sed '1!w out' a.py", "mixed"),
        ("sed '$!{p;w out\n}' a.py", "mixed"),
        ("sed 's/a/b/gw out' a.py", "mixed"),
        ("sed 's/;/;/;e id' a.py", "mixed"),
        ("sed '/a\\/b/,$ e id' a.py", "mixed"),
        ("grep -nefoo README.md", "docs"),
        ("sed -nep README.md", "docs"),
        ("grep -ne foo README.md", "docs"),
        ("cat a.py | sed '1e id'", "mixed"),
        ("cat a.py; echo ok > out", "mixed"),
        ('echo "$(cat a.py)" > out', ""),
        ("sed -n -e p -- -index.py", "code"),
        ("find . -fprintf out '%p'", ""),
        ("find . -okdir rm {} +", ""),
        ("fd --exec-batch rm", ""),
        ("find . -name '*.pyc' -delete", ""),
        ("find . -name '*.py' -exec rm {} +", ""),
        ('echo "$(cat a.py)"', "mixed"),
        ("x=$(grep foo a.py)", ""),
        ("cat a.py; pytest -q", "mixed"),
        ("pytest -q | tail -3", ""),
        ("ddflow show X | grep state", ""),
        ("sed -i s/a/b/ a.py", ""),
        ("cat > a.py <<'E'\ngrep foo a.py\nE", ""),
        ("python3 - <<'E'\nimport os\nE", ""),
        ("echo done", ""),
        ("echo 'it", ""),
        ("cat 'a.py", "mixed"),
    ],
)
def test_a_shell_command_is_navigation_by_what_it_reads(command, kind):
    """The first stage of a pipeline decides: `ddflow show X | grep` reads no file."""
    assert TN.look("Bash", {"command": command}).kind == kind


@pytest.mark.parametrize(
    "name, given, kind, whole",
    [
        ("Read", {"file_path": "/x/a.py"}, "code", True),
        ("Read", {"file_path": "/x/a.py", "offset": 5, "limit": 9}, "code", False),
        ("Read", {"file_path": "/x/a.md"}, "docs", False),
        ("Read", {"file_path": "/tmp/x/tasks/b.output"}, "output", False),
        ("Grep", {"pattern": "x", "path": "src"}, "code", False),
        ("Glob", {"pattern": "**/*.py"}, "code", False),
        ("Bash", {"command": "cat a.py"}, "code", True),
        ("Bash", {"command": "cat a.py | head"}, "code", False),
        ("Edit", {"file_path": "/x/a.py"}, "", False),
    ],
)
def test_the_tools_of_the_harness_too(name, given, kind, whole):
    got = TN.look(name, given)
    assert (got.kind, got.whole) == (kind, whole)


def test_a_mixed_command_counts_by_the_part_of_it_that_looks_at_code():
    given = {"command": "cd /x; cat a.py; grep foo b.py; pytest -q; cat notes.md"}
    got = TN.look("Bash", given)
    assert got.kind == "mixed" and got.part == 0.5
    assert TN.look("Bash", {"command": "cat a.py"}).part == 1
