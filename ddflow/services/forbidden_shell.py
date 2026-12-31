"""The shell-text scanning half of the forbidden-command check: spans, heredocs and continuations (split out of `forbidden.py`, r-small-files)."""

from __future__ import annotations

#: What may come right before a `#` that begins a comment: a blank, or an operator
#: (`)`, `(`, `<`, `>`, `;`, `&`, `|`) -- bash starts a comment after any of these, not
#: only after a blank. `{` and `}` are reserved words that need a blank, not operators:
#: a `#` glued to them is a literal `#` inside a word. `\r` is not a blank to the shell:
#: a `#` glued to it stays inside the word, so a `;` after it is a separator, not a comment
#: (B-forbidden-guard-multiline-quote-bypass critic #1). The one exception: a `)` that
#: closes a `$(` / `<(` / `>(` substitution is NOT a boundary (bash glues the `#` to the
#: substitution's value), decided in `_comment` against the recorded closing parens.
_COMMENT_BOUNDARY = " \t\n;|&()<>"


def _heredoc_name(line: str, i: int, n: int) -> tuple[str, int]:
    """The here-doc delimiter name (quotes removed) and the index one past the word, parsed from
    `i`: the word ends at the first UNQUOTED space/tab or shell operator; a `'...'`/`"..."` inside
    it is part of the word and may hold those chars (inside a double quote a backslash escapes
    only dollar, backtick, double quote or backslash) (Bdd23c77383)."""
    name: list[str] = []
    while i < n and line[i] not in " \t\r;|&()<>\n":
        c = line[i]
        if c == "\\":
            name.append(line[i + 1] if i + 1 < n else "\\")
            i += 2
        elif c in {"'", '"'}:
            q = c
            i += 1
            while i < n and line[i] != q:
                if line[i] == "\\" and i + 1 < n:
                    nxt = line[i + 1]
                    if q == '"' and nxt in ("$", "`", '"', "\\"):
                        name.append(nxt)  # a backslash quote-removes these four
                        i += 2
                    else:
                        name.append(line[i])  # an unmatched backslash stays, the next char too
                        i += 1
                else:
                    name.append(line[i])
                    i += 1
            i += 1
        else:
            name.append(c)
            i += 1
    return "".join(name), i


class HeredocName(str):
    """A here-doc delimiter name that remembers whether its word was quoted (``'EOF'``,
    ``"EOF"``, ``\\EOF``): the shell expands an UNQUOTED body's ``$(...)``, never a quoted one's
    (B18ba25d47b). It compares and strips as the plain name, so callers that match the
    terminator line need no change."""

    quoted: bool = False
    dash: bool = False  #: `<<-`: the terminator may be indented with tabs (never spaces)


def terminates(line: str, name: str) -> bool:
    """Does ``line`` end the here-doc named ``name``? Only an exact line does (a `<<-` one may
    lead with tabs): an indented or space-padded ` EOF` is body data, as bash reads it."""
    line = line.removesuffix("\r")  # a CRLF line still ends it: `\r` is not part of the word
    return line == name or (getattr(name, "dash", False) and line.lstrip("\t") == name)


def _heredoc_word(line: str, i: int, n: int) -> tuple[str, int] | None:
    """The here-doc delimiter name and the index one past the `<<` word at `i` (its first `<`),
    or None when the `<<` opens none: a `<<<` here-string, a `(<<` or `1<<` shift."""
    if i > 0 and (line[i - 1] == "<" or line[i - 1] == "(" or line[i - 1].isdigit()):
        return None  # `<<<`, `(<<` or a shift: not a here-doc (the `(?<![<\d(])` guard)
    i += 2  # past `<<`
    if i < n and line[i] == "<":
        return None  # `<<<` here-string and shell additions to it
    dash = i < n and line[i] == "-"
    if dash:
        i += 1
    while i < n and line[i] in " \t\r":
        i += 1
    name, end = _heredoc_name(line, i, n)
    word = HeredocName(name)
    word.quoted = any(c in line[i:end] for c in "'\"\\")
    word.dash = dash
    return word, end


def _dquote_close(line: str, i: int, n: int) -> tuple[str, int]:
    """The ``(quote open, index past the close)`` of a double quote, scanning from `i` (a char
    INSIDE it): ``("", past the close)``, or (``'"'``, `n`) when it stays open to the line's
    end (including an empty ``""`` whose close is the line's last char, which still CLOSES it);
    a backslash escapes the next char, so a ``\\"`` is not the close."""
    j = i
    while j < n and line[j] != '"':
        if line[j] == "\\" and j + 1 < n:
            j += 2
        else:
            j += 1
    return ("", j + 1) if j < n else ('"', n)


def _comment_here(line: str, i: int, escaped: set[int]) -> bool:
    """The ``#`` at `i` begins a comment: at the line's start, or after a `_COMMENT_BOUNDARY`
    char that is not a backslash-escaped data char (an escaped boundary is literal text)."""
    return i == 0 or (line[i - 1] in _COMMENT_BOUNDARY and i - 1 not in escaped)


def _heredoc_openers(line: str, quote: str) -> tuple[list[str], str]:
    """The `<<` heredoc markers on `line` that sit OUTSIDE a quote, and the quote (if any)
    still open at the line's end. A `<<` inside `'...'`/`"..."` is literal text, not a heredoc
    (Bdd23c77383); an escaped ``\\<`` is not a marker, and a `'`/`"` inside a comment is data,
    not a quote opener. ``quote`` is the quote open from earlier lines: a quote may span lines,
    and a `<<` it swallows is still literal."""
    ms: list[str] = []
    i, n = 0, len(line)
    escaped: set[int] = set()
    while i < n:
        c = line[i]
        if quote == "'":
            j = line.find("'", i)
            if j < 0:
                return ms, "'"  # the single quote stays open to the next line
            quote, i = "", j + 1
        elif quote == '"':
            quote, i = _dquote_close(line, i, n)  # a quote opened on an earlier line: its close
        elif c == "\\":
            if i + 1 < n:
                escaped.add(i + 1)
            i += 2 if i + 1 < n else 1
        elif c == "#" and _comment_here(line, i, escaped):
            i = n  # a comment runs to end of line: its `'`/`"` are data, not quote openers
        elif c == "'":
            quote, i = "'", i + 1
        elif c == '"':
            quote, i = _dquote_close(line, i + 1, n)
        elif c == "<" and i + 1 < n and line[i + 1] == "<":
            w = _heredoc_word(line, i, n)
            if w is not None:
                ms.append(w[0])
                i = w[1]
                continue
            i += 1
        else:
            i += 1
    return ms, quote


def _strip_heredocs(text: str) -> str:
    """The command line without heredoc bodies, which are data, not commands. A `<<` that
    opens no body (a here-string, a shift, a quoted `a<<b`, a `<<` inside a quote) drops
    nothing: only a terminator line that really follows makes it a heredoc."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    quote = ""
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        ms, quote = _heredoc_openers(line, quote)
        for m in ms:
            end = next((j for j in range(i, len(lines)) if terminates(lines[j], m)), None)
            if end is None:
                break  # an unterminated body runs to the end: no later marker claims its lines
            i = end + 1  # every body on the line, in order, as the shell reads them
    return "\n".join(out)


def heredoc_substitutions(text: str) -> list[str]:
    """The interiors of the command substitutions in the bodies of here-docs whose delimiter is
    UNQUOTED: the shell expands those, so they still run (B18ba25d47b); a quoted one's body is
    data. In a body only a backslash, a backquote and `$(` are special -- a `'`, `"` or `#` is a
    plain character -- so the body is not read as shell syntax, only searched for them."""
    lines = text.split("\n")
    found: list[str] = []
    i, quote = 0, ""
    while i < len(lines):
        ms, quote = _heredoc_openers(lines[i], quote)
        i += 1
        for m in ms:
            end = next((j for j in range(i, len(lines)) if terminates(lines[j], m)), None)
            body = lines[i:] if end is None else lines[i:end]  # unterminated: runs to the end
            if getattr(m, "dash", False):
                body = [ln.lstrip("\t") for ln in body]  # `<<-` drops leading tabs first
            if not getattr(m, "quoted", True):
                found.extend(_body_substitutions("\n".join(body)))
            if end is None:
                return found
            i = end + 1
    return found


def _body_substitutions(body: str) -> list[str]:
    """The `$(`...`)` and backquoted interiors of an expanded here-doc body: continuations joined
    first (bash drops a backslash-newline there, quotes or not), then each substitution's interior found by
    the scanner's own `_sub_body` (quotes, `${...}`, nesting and `case` inside it hold)."""
    text = _join_body_lines(body)
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
        elif text[i] == "`" or text.startswith("$(", i):
            i = _sub_body(text, n, out, set(), i)
        else:
            i += 1
    return out


def _join_body_lines(body: str) -> str:
    """An expanded here-doc body with each backslash-newline dropped: unlike a command line,
    a `'` there is a plain character, so no quote keeps a continuation (roborev 5412)."""
    out: list[str] = []
    i, n = 0, len(body)
    while i < n:
        if body[i] == "\\" and i + 1 < n:
            if body[i + 1] != "\n":
                out.append(body[i : i + 2])
            i += 2
        else:
            out.append(body[i])
            i += 1
    return "".join(out)


def _join_dquoted(text: str, n: int, i: int, out: list[str], comments: bool = False) -> int:
    """Copy the `"..."` that opens at `i` to `out` without its continuations; the index after
    it. With ``comments`` a `$(...)` in it is read as a command line: its comments stay whole."""
    out.append('"')
    j = i + 1
    while j < n and text[j] != '"':
        if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
            j += 2  # a continuation inside the double quote: dropped
        elif text[j] == "\\":
            out.append(text[j : j + 2])
            j += 2
        elif comments and text.startswith("$(", j):
            end = min(_sub_body(text, n, [], set(), j), n)
            out.append("$(" + _strip_continuations(text[j + 2 : end], comments))
            j = end
        else:  # includes a `'`, which is literal inside a double quote
            out.append(text[j])
            j += 1
    if j < n:
        out.append('"')
        j += 1
    return j


def _starts_word(out: list[str]) -> bool:
    """What has been read so far, continuations gone, ends where a word may start: nothing, or
    a `_COMMENT_BOUNDARY` char that no backslash quotes."""
    if not out:
        return True
    last = out[-1]
    return last[-1] in _COMMENT_BOUNDARY and not (len(last) == 2 and last[0] == "\\")


def _strip_continuations(text: str, comments: bool = False) -> str:
    """`text` with a backslash-newline removed (a line continuation joins a `$` / backtick over
    the break, so it is still a command substitution). A single quote keeps its backslash; `'`
    inside a `"..."` is literal. With ``comments`` a comment is kept as it stands: bash continues
    none, so the line after it is a command of its own."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if comments and c == "#" and _starts_word(out):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(text[i:j])
            i = j
        elif _ansi_at(text, n, i):
            j = _ansi_c_end(text, n, i)
            out.append(text[i:j])
            i = j
        elif c == "'":
            j = text.find("'", i + 1)
            out.append(text[i:] if j < 0 else text[i : j + 1])
            i = n if j < 0 else j + 1
        elif c == '"':
            i = _join_dquoted(text, n, i, out, comments)
        elif c == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
        elif c == "\\" and i + 1 < n:  # an escape: the quoted char is not a quote opener
            out.append(text[i : i + 2])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _ansi_c_end(text: str, n: int, k: int) -> int:
    """Index after the `$'...'` that opened at `k`; a `\\'` inside is a literal quote, not the
    close, so `_find_body` must not take it for one (bash ANSI-C quoting)."""
    i = k + 2
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
        elif text[i] == "'":
            return i + 1
        else:
            i += 1
    return n


def _ansi_at(text: str, n: int, k: int) -> bool:
    """Does `text[k]` open a `$'...'` (bash ANSI-C quote)?"""
    return text[k] == "$" and k + 1 < n and text[k + 1] == "'"


def _bare_word(text: str, n: int, k: int, word: str) -> bool:
    """`text[k:]` starts the bare keyword `word` -- a word boundary on each side."""
    if not text.startswith(word, k):
        return False
    if k > 0 and text[k - 1] not in " \t\r\n;|&(":
        return False
    end = k + len(word)
    return end >= n or not (text[end].isalnum() or text[end] == "_")


def _case_end(text: str, n: int, k: int, bodies: list[str], sub_close: set[int]) -> int:
    """Index after the `esac` that closes the `case` at `k`; a quoted, commented or escaped
    span is text, so an `esac` inside it is not the keyword that ends the case (a double
    quote, `$(` body or backtick body a case arm holds is skipped too, so an `esac` a quote
    swallows does not drop the depth -- B-forbidden-guard-multiline-quote-bypass critic #2)."""
    depth = 1
    k += 4
    while k < n and depth:
        if text[k] == "#" and _comment(text, k, -1, sub_close):
            k2 = text.find("\n", k)
            k = k2 if k2 >= 0 else n
        elif text[k] == "'":
            k2 = text.find("'", k + 1)
            k = k + 1 if k2 < 0 else k2 + 1
        elif _ansi_at(text, n, k):
            k = _ansi_c_end(text, n, k)
        elif text[k] == '"':
            k = _dquote_end(text, n, bodies, sub_close, k)
        elif text[k] == "`" or (text[k] in "$<>" and k + 1 < n and text[k + 1] == "("):
            k = _sub_body(text, n, bodies, sub_close, k)
        elif text[k] == "\\":
            k += 2 if k + 1 < n else 1
        elif _bare_word(text, n, k, "case"):
            depth += 1
            k += 4
        elif _bare_word(text, n, k, "esac"):
            depth -= 1
            k += 4
        else:
            k += 1
    return k


def _comment(text: str, k: int, j: int, sub_close: set[int]) -> bool:
    """`text[k]` is the `#` of a comment that starts right there: the body that opened at `j`
    begins with it, or the char before it is in `_COMMENT_BOUNDARY` -- but a `)` that closed a
    `$(` / `<(` / `>(` substitution is NOT one: bash keeps the `#` literal, glued to the
    substitution's value, so a `;` after it still separates a command
    (B-forbidden-guard-multiline-quote-bypass residual: `echo $(echo hi)#; git push` runs
    `git push`)."""
    if text[k] != "#":
        return False
    if k == j:
        return True
    prev = text[k - 1]
    if prev == ")":
        return k - 1 not in sub_close
    return prev in _COMMENT_BOUNDARY


def _has_esac(text: str, n: int, k: int) -> bool:
    """A `case` at `k` opens a case STATEMENT, whose `)` separators are pattern terminators,
    only if a bare `esac` closes it somewhere ahead; a bare `case` WORD (`echo case`) has none
    and is just a word (B-forbidden-guard-multiline-quote-bypass bare-case)."""
    j = text.find("esac", k + 4)
    while j >= 0:
        if _bare_word(text, n, j, "esac"):
            return True
        j = text.find("esac", j + 1)
    return False


def _param_end(text: str, n: int, bodies: list[str], sub_close: set[int], k: int) -> int:
    """Index just past the `}` that closes the `${` parameter expansion at `k`. The braces nest
    (``${x:-${y}}``), and a `}` / `)` inside a quoted span, an escape or a `$(` / backtick body
    in between is part of the expansion, never the closing `}` -- so a `)` inside the expansion
    is not the close of an enclosing `$(` body, and a `$(` a ``${x:-...}`` holds still records
    its body (B-forbidden-guard-multiline-quote-bypass critic #2)."""
    depth = 1
    i = k + 2
    while i < n and depth:
        if text[i] == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            i += 2
        elif text[i] == "}":
            depth -= 1
            i += 1
        elif text[i] == "\\" and i + 1 < n:
            i += 2
        elif text[i] == "'":
            j = text.find("'", i + 1)
            i = i + 1 if j < 0 else j + 1
        elif text[i] == '"':
            i = _dquote_end(text, n, bodies, sub_close, i)
        elif text[i] == "`" or text[i : i + 2] in ("$(", "<(", ">("):
            i = _sub_body(text, n, bodies, sub_close, i)
        else:
            i += 1
    return i


def _find_body(
    text: str,
    n: int,
    bodies: list[str],
    sub_close: set[int],
    j: int,
    closer: str,
    case_ok: bool = True,
) -> int:
    """The index of `closer` for the `$(` / backtick opened before `j`; nested quotes,
    substitutions and a nested `( ... )` subshell inside are navigated (so the first plain `)`
    is not taken for this body's close) but mark no newline. An escaped closer is not the end.
    ``case_ok`` is False inside a `$((` arithmetic body, whose `case`/`esac` are arithmetic
    tokens, not a shell case statement (B-forbidden-guard-multiline-quote-bypass critic: a
    post-arithmetic `esac` must not swallow a later command)."""
    k = j
    while k < n:
        if text[k] == closer:
            return k
        k = _skip_span(text, n, bodies, sub_close, k, j, closer, case_ok)
    return k


def _skip_span(
    text: str,
    n: int,
    bodies: list[str],
    sub_close: set[int],
    k: int,
    j: int,
    closer: str,
    case_ok: bool = True,
) -> int:
    """Index after the span that starts at `k` when it is data, not `closer`: a comment (its
    `)` is text), a nested `( ... )` subshell, a `case` statement, a quote, an escape, a
    `${...}` parameter expansion, or a nested substitution. A plain char is not a span (one
    past it)."""
    if _comment(text, k, j, sub_close):
        k2 = text.find("\n", k)
        return k2 if k2 >= 0 else n
    c = text[k]
    if closer == ")" and c == "(":
        # a nested ( ... ) subshell: its plain `)` (and a `#` after it) is not this body's
        # close, so skip to one past it (groq critic: `echo $( (echo hi) )#; git push`).
        return _find_body(text, n, bodies, sub_close, k + 1, ")", case_ok) + 1
    if case_ok and closer == ")" and _bare_word(text, n, k, "case") and _has_esac(text, n, k):
        return _case_end(
            text, n, k, bodies, sub_close
        )  # a case's `)` separators end patterns, not this `$(` body
    if c == "'":
        k2 = text.find("'", k + 1)
        return k + 1 if k2 < 0 else k2 + 1
    if _ansi_at(text, n, k):
        return _ansi_c_end(text, n, k)
    if c == '"':
        return _dquote_end(text, n, bodies, sub_close, k)
    if c == "\\":  # an escaped closer (\) / \`) is not the end of the body
        return k + 2 if k + 1 < n else k + 1
    if text[k : k + 2] == "${":
        return _param_end(
            text, n, bodies, sub_close, k
        )  # a `)` inside ${...} is not this body's close
    if c == "`" or text[k : k + 2] in ("$(", "<(", ">("):
        return _sub_body(text, n, bodies, sub_close, k)
    return k + 1


def _dquote_end(text: str, n: int, bodies: list[str], sub_close: set[int], j: int) -> int:
    """The index after the `"` that opened at `j`, recursing into the `$(` / backtick bodies a
    double-quoted span holds. `<(` / `>(` are NOT special inside double quotes: bash prints
    them literally and runs no command, so they stay text
    (B-forbidden-guard-multiline-quote-bypass critic #5, dquote process substitution)."""
    k = j + 1
    while k < n:
        cc = text[k]
        if cc == '"':
            return k + 1
        if cc == "\\":
            k += 2 if k + 1 < n else 1
        elif cc == "`" or (cc == "$" and k + 1 < n and text[k + 1] == "("):
            k = _sub_body(text, n, bodies, sub_close, k)
        else:
            k += 1
    return k


def _sub_body(text: str, n: int, bodies: list[str], sub_close: set[int], k: int) -> int:
    """Index just past the substitution that opened at `k`: a backtick (closer `` ` ``), a `$(` or
    a `<(` / `>(` process substitution (closer `)`); its body is recorded (a nested
    substitution's commands run as commands). A `$((` arithmetic expansion runs no commands,
    but its closing `))` still keeps a following `#` literal, so its OUTER `)` is recorded."""
    is_arith = text[k] == "$" and k + 2 < n and text[k + 1] == "(" and text[k + 2] == "("
    closer = "`" if text[k] == "`" else ")"
    start = k + 3 if is_arith else (k + 2 if text[k] != "`" else k + 1)
    k2 = _find_body(text, n, bodies, sub_close, start, closer, case_ok=not is_arith)
    if is_arith:
        sub_close.add(k2 + 1)  # the outer `)` of `$((...))`: bash glues a following `#` to it
        return k2 + 2
    bodies.append(text[start:k2])
    if closer == ")":
        sub_close.add(k2)
    return k2 + 1
