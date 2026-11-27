"""A quoted heredoc's body is data: its `$(...)` never runs, so no command is read from it
(B18ba25d47b). An UNQUOTED heredoc body is expanded by the shell, so a `$(...)` in it does run
and is still checked.

Seen 2026-11-26: `cat > file <<'PYEOF'` whose Python source held the text
`"$(git restore --staged x)"` was refused as a `git restore` discard.
"""

from __future__ import annotations

from ddflow.services.forbidden import _commands

DISCARD = "git restore --staged x"


def _restores(text: str) -> bool:
    return any("restore" in c for c in _commands(text))


def test_a_substitution_in_a_quoted_heredoc_body_is_data():
    text = "cat > probe.py <<'PYEOF'\nprint(\"$(" + DISCARD + ')")\nPYEOF\n'
    assert not _restores(text)


def test_a_double_quoted_delimiter_is_quoted_too():
    text = 'cat > probe.py <<"PYEOF"\necho "$(' + DISCARD + ')"\nPYEOF\n'
    assert not _restores(text)


def test_a_backquoted_substitution_in_a_quoted_heredoc_body_is_data():
    text = "cat > probe.py <<'PYEOF'\nx = `" + DISCARD + "`\nPYEOF\n"
    assert not _restores(text)


def test_a_substitution_in_an_unquoted_heredoc_body_still_runs():
    text = "cat > out.txt <<EOF\n$(" + DISCARD + ")\nEOF\n"
    assert _restores(text)


def test_a_substitution_outside_any_heredoc_still_runs():
    assert _restores('echo "$(' + DISCARD + ')"\n')
    assert _restores("cat > f <<'EOF'\ndata\nEOF\necho \"$(" + DISCARD + ')"\n')


def test_single_quotes_in_an_unquoted_body_are_literal_and_hide_nothing():
    """roborev 5404: in an unquoted heredoc body a quote is a plain character, so a substitution
    written inside '...' is still expanded and still checked."""
    assert _restores("cat <<EOF\n'$(" + DISCARD + ")'\nEOF\n")
    assert _restores("cat <<EOF\n'`" + DISCARD + "`'\nEOF\n")


def test_a_quoted_body_a_shell_runs_is_still_commands():
    """deepseek on 889c4b216: `cat <<'EOF' | bash` runs the body, so its substitutions count."""
    assert _restores("cat <<'EOF' | bash\n$(" + DISCARD + ")\nEOF\n")


def test_a_shell_fed_body_inside_a_sh_c_payload_is_still_commands():
    """deepseek on 0edde91e9: the `sh -c` descent also scans a body a shell reads."""
    assert _restores('bash -c \'cat <<"EOF" | bash\n$(' + DISCARD + ")\nEOF\n'")


def test_a_hash_in_an_unquoted_body_is_no_comment():
    """roborev 5407 #1: in a heredoc body `#` is data, so a later substitution still runs."""
    assert _restores("cat <<EOF\n# note $(" + DISCARD + ")\nEOF\n")


def test_quotes_inside_a_substitution_in_an_unquoted_body_keep_their_meaning():
    """roborev 5407 #2: a quoted path inside the substitution stays one word."""
    text = "cat <<EOF\n$(git restore --staged 'a b')\nEOF\n"
    cmds = _commands(text)
    assert any("restore" in c and "a b" in c for c in cmds), cmds


def test_a_paren_in_a_parameter_expansion_does_not_end_the_substitution():
    """roborev 5411 #1: `${x:-)}` inside the substitution is not its close."""
    assert _restores("cat <<EOF\n$(echo ${x:-)}; " + DISCARD + ")\nEOF\n")


def test_a_continuation_in_an_unquoted_body_joins_the_substitution():
    """roborev 5411 #2: bash drops backslash-newline in an unquoted body, forming `$(...)`."""
    assert _restores("cat <<EOF\n$\\\n(" + DISCARD + ")\nEOF\n")


def test_a_continuation_inside_literal_quotes_still_joins():
    """roborev 5412: quotes are literal in the body, so `'$\\<newline>(...)'` still runs."""
    assert _restores("cat <<EOF\n'$\\\n(" + DISCARD + ")'\nEOF\n")


def test_only_an_exact_line_ends_the_body():
    """roborev 5413: ` EOF` is body data for `<<`; a tab-indented one ends a `<<-` body."""
    assert _restores("cat <<EOF\n EOF\n'$(" + DISCARD + ")'\nEOF\n")
    assert not _restores("cat <<-'EOF'\n$(" + DISCARD + ")\n\tEOF\n")


def test_a_dash_body_drops_its_tabs_before_expansion():
    """roborev 5422 #1: `<<-` strips leading tabs, so `$\\<newline><tab>(...)` forms `$(...)`."""
    assert _restores("cat <<-EOF\n$\\\n\t(" + DISCARD + ")\n\tEOF\n")


def test_an_unterminated_body_is_not_claimed_by_a_later_marker():
    """roborev 5422 #2: `cat <<A <<'B'` with no `A` line: A's unquoted body runs to the end, so
    the `B` line is data and the substitution after it still runs."""
    assert _restores("cat <<A <<'B'\nx\nB\n$(" + DISCARD + ")\n")


def test_a_quoted_body_inside_a_sh_c_payload_is_data_too():
    """roborev 5425: the `sh -c` descent uses the same heredoc-aware substitution scan."""
    assert not _restores('bash -c \'cat <<"EOF"\n$(' + DISCARD + ")\nEOF\n'")


def test_every_heredoc_on_one_line_is_stripped():
    """roborev 5407 #3: `cat <<A <<'B'` has two bodies, both data."""
    text = "cat <<'A' <<'B'\nfirst\nA\n$(" + DISCARD + ")\nB\n"
    assert not _restores(text)
