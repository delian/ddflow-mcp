"""A backslash at the end of a comment continues nothing: bash runs the next line
(B-guard-comment-backslash-hides-next-line). The texts here are only parsed, never run."""

from __future__ import annotations

import pytest

from ddflow.config import Config
from ddflow.services import forbidden as FB


def _refused(text: str) -> bool:
    return FB.check(text, Config(), cwd="/tmp") is not None


@pytest.mark.parametrize(
    "text",
    [
        "echo hi # c\\\ngit push origin main",
        "echo hi # c\\\\\ngit push origin main",
        "echo hi # c\\\\\\\ngit push origin main",
        "# c\\\ngit push origin main",
        "echo hi\t# c\\\ngit push origin main",
        "echo hi;# c\\\ngit push origin main",
        "true &&# c\\\ngit push origin main",
        "echo hi |# c\\\ngit push origin main",
        "(# c\\\ngit push origin main)",
        "echo hi >/dev/null # c\\\ngit push origin main",
        "echo $(echo hi # c\\\ngit push origin main\n)",
        "echo hi # c\\\r\ngit push origin main\r",
        "echo 'a' # c\\\ngit push origin main",
        'echo "$(true # c\\\ngit push origin main)"',
        'echo "x $(echo "y" # c\\\ngit push origin main) z"',
        'echo "${X:-$(true # c\\\ngit push origin main)}"',
        "echo x \\\n# c\\\ngit push origin main",
    ],
)
def test_the_line_after_a_comment_is_judged(text):
    assert _refused(text)


@pytest.mark.parametrize(
    "text",
    [
        "git pu\\\nsh origin main",
        "git \\\npush origin main",
        "echo 'x # c' ; git pu\\\nsh",
        'echo "x # c" ; git pu\\\nsh',
        "echo a#b ; git pu\\\nsh",
        "echo \\# ; git pu\\\nsh",
        # a `)` that closed a substitution glues the `#`: no comment, so the line goes on
        "echo $(echo hi)# ; git pu\\\nsh",
        "echo hi # note\ngit pu\\\nsh",
    ],
)
def test_a_real_continuation_is_still_joined(text):
    assert _refused(text)


@pytest.mark.parametrize(
    "text",
    [
        "echo hi # git push",
        "echo hi # c\\\necho done",
        "echo a#b \\\ngit push",
        # the `#` is glued to what came before the continuation: no comment, one line
        "echo foo\\\n#bar\\\ngit push",
        "echo \\ \\\n# c\\\ngit push",
        "cat <<'E'\n# c\\\ngit push\nE",
    ],
)
def test_what_the_shell_does_not_run_is_not_refused(text):
    assert not _refused(text)
