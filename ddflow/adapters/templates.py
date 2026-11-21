"""The `Templates` port: the ONE place text templates are rendered.

`ddflow` takes no runtime dependencies -- that is what lets it install inside a sandbox
with no package index -- so Jinja2 can never be required. But a project that already has
it gets loops, conditionals and filters for free, and the shipped templates are written in
the subset both renderers agree on.

Two shapes, one seam:

- `render(text, **vars)` renders a template STRING;
- `render_from(directory, template, **vars)` renders a template FILE under `directory`.

The default adapter is `JinjaRenderer` (Jinja2 when importable, a strict stdlib renderer
otherwise); the fake `FakeTemplates` is that same strict stdlib renderer, so a test never
imports Jinja2. Strict about unknown variables: an undefined name raises rather than
rendering empty -- a prompt silently missing the diff it was supposed to carry is the
vacuous-review failure in template form.
"""

from __future__ import annotations

import functools
import importlib
import re
import types
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .ports import port


class TemplateError(RuntimeError):
    """A template could not render: an undefined name, a syntax error, or a construct
    the fallback engine does not understand."""


class SandboxViolation(TemplateError):
    """A template reached for something outside the sandbox: a private or dunder attribute,
    a call that is not on the allow-list, a mutation. Names the template and the line; a
    template may come from a clone, an org layer or an imported pack (bug B7c5f77dd3e)."""


@port
@runtime_checkable
class Templates(Protocol):
    """Render template text strictly. Home: `ddflow.adapters.templates` (`JinjaRenderer`);
    fake `FakeTemplates`."""

    def render(self, text: str, **vars: Any) -> str:
        """`text` with `vars` substituted; a missing name raises `TemplateError`."""

    def render_from(self, directory: Path | str, template: str, **vars: Any) -> str:
        """Template file `template` under `directory`, rendered with `vars`; strict."""


def _read(directory: Path | str, name: str) -> str:
    path = Path(directory) / name
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateError(f"template file {path}: {exc}") from exc


# -- the sandbox ---------------------------------------------------------------------
# A template can come from a cloned repository (`.ddflow/prompts/`), an org layer or an
# imported pack, so it never runs in a plain Jinja environment: `{{ cycler.__init__.
# __globals__.os.getpid() }}` would run code with the user's rights. Immutable sandbox
# (no list/dict mutation) plus an allow-list of what a template may CALL.

#: Receivers whose C-implemented methods a template may call (`'a b'.split()`, `d.items()`):
#: pure value types, none touches the file system, the network or the process.
_VALUE_TYPES = (
    str, bytes, int, float, complex, bool, list, tuple, dict, set, frozenset, range,
    date, datetime, time, timedelta, Decimal,
)  # fmt: skip

_FORMAT_MARK = "_ddflow_safe_format"

#: Rendered-text lines in a refusal are cut to this many characters.
_EXPR_CUT = 120


def _is_value_method(obj: object) -> bool:
    """A builtin method bound to a plain value (`str.split`, `dict.items`). A method a
    Python subclass defines is a `MethodType`, not a builtin, and is refused."""
    return isinstance(obj, types.BuiltinMethodType) and isinstance(
        getattr(obj, "__self__", None), _VALUE_TYPES
    )


@functools.cache
def _sandbox_class() -> type:
    """The sandbox environment class, built on first use (jinja2 is a heavy import and
    optional). Reached through importlib: the deferred-import ratchet counts `import`
    statements inside functions."""
    sandbox = importlib.import_module("jinja2.sandbox")
    runtime = importlib.import_module("jinja2.runtime")
    utils = importlib.import_module("jinja2.utils")
    allowed_types = (
        runtime.Macro, runtime.LoopContext, runtime.BlockReference, runtime.Undefined,
        utils.Cycler, utils.Joiner,
    )  # fmt: skip

    class _Sandbox(sandbox.ImmutableSandboxedEnvironment):  # type: ignore[misc,name-defined]
        def wrap_str_format(self, value: Any) -> Any:
            wrapped = super().wrap_str_format(value)
            if isinstance(wrapped, types.FunctionType):
                setattr(wrapped, _FORMAT_MARK, True)
            return wrapped

        def is_safe_callable(self, obj: Any) -> bool:
            if not super().is_safe_callable(obj):
                return False
            if isinstance(obj, allowed_types) or _is_value_method(obj):
                return True
            if getattr(obj, _FORMAT_MARK, False):  # the sandbox's own `str.format` wrapper
                return True
            if isinstance(obj, types.MethodType) and isinstance(obj.__self__, allowed_types):
                return True  # `cycler.next()`, `loop.cycle(...)`
            # the environment's own globals (`range`, `dict`, `cycler`, `joiner`,
            # `namespace`) and nothing a caller put in the render variables
            return any(obj is g for g in self.globals.values())

    return _Sandbox


def _tidy(env: Any) -> None:
    """Drop the one global backed by `random`: a prompt must render the same twice."""
    env.globals.pop("lipsum", None)


def _violation(
    exc: Exception, name: str, source: str, directory: Path | str | None = None
) -> SandboxViolation:
    """The refusal: template, line, the line's text and Jinja's reason -- never a traceback
    and never a variable's value (the reason names a type, not the value). The INNERMOST
    template frame decides the file, so a refusal inside an `{% include %}` names the
    included file and its line, not the includer."""
    lineno, filename = 0, ""
    tb = exc.__traceback__
    while tb is not None:
        if "__jinja_exception__" in tb.tb_frame.f_globals:  # a compiled template's frame
            lineno, filename = tb.tb_lineno, tb.tb_frame.f_code.co_filename
        tb = tb.tb_next
    if filename and filename != "<template>":
        path = Path(filename)
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            pass  # keep the top-level source: the line may then be the includer's
        else:
            name = path.name if directory is None else _relative(path, directory)
    lines = source.splitlines()
    where = f" line {lineno}" if lineno else ""
    shown = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else ""
    if len(shown) > _EXPR_CUT:
        shown = shown[:_EXPR_CUT] + "..."
    ctx = f" in `{shown}`" if shown else ""
    return SandboxViolation(f"template {name}{where}: refused by the template sandbox{ctx}: {exc}")


def _relative(path: Path, directory: Path | str) -> str:
    try:
        return path.relative_to(Path(directory)).as_posix()
    except ValueError:
        return path.name


class JinjaRenderer:
    """The default adapter: Jinja2 when importable, the strict stdlib renderer otherwise."""

    def render(self, text: str, **vars: Any) -> str:
        try:
            import jinja2
        except ImportError:
            return _render_stdlib(text, vars)
        # These templates are generally markdown/plain-text prompts, so keep string-template
        # autoescaping disabled while still using Jinja's context-aware autoescape policy.
        env = _sandbox_class()(  # nosec B701: markdown prompts; the sandbox is the point
            undefined=jinja2.StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
            autoescape=jinja2.select_autoescape(
                enabled_extensions=("html", "htm", "xml"),
                default_for_string=False,
                default=False,
            ),
        )
        _tidy(env)
        try:
            return env.from_string(text).render(**vars)
        except jinja2.exceptions.SecurityError as exc:
            raise _violation(exc, "<string>", text) from None
        except jinja2.TemplateError as exc:
            raise TemplateError(str(exc)) from exc

    def render_from(self, directory: Path | str, template: str, **vars: Any) -> str:
        # File layouts keep their trailing newline and their block newlines (the lane
        # provider blocks are JSON, the instructions are markdown); both engines agree.
        try:
            import jinja2
        except ImportError:
            return _render_file_stdlib(_read(directory, template), vars)
        env = _sandbox_class()(  # nosec B701: markdown/json files; the sandbox is the point
            loader=jinja2.FileSystemLoader(str(directory)),
            undefined=jinja2.StrictUndefined,
            keep_trailing_newline=True,
            autoescape=jinja2.select_autoescape(
                enabled_extensions=("html", "htm", "xml"),
                default_for_string=False,
                default=False,
            ),
        )
        _tidy(env)
        try:
            return env.get_template(template).render(**vars)
        except jinja2.exceptions.SecurityError as exc:
            raise _violation(exc, template, _read(directory, template), directory) from None
        except jinja2.TemplateError as exc:
            raise TemplateError(str(exc)) from exc


#: The one stateless instance callers default to; a test passes `FakeTemplates` instead.
DEFAULT = JinjaRenderer()


# -- the strict stdlib renderer (the subset both renderers agree on) -------------------
# Moved here from `ddflow.services.prompts` so the false engine lives beside the port it
# is the fake stand-in for, and every render goes through the seam above.

#: One pass over the source finds every construct. Ordered so a comment wins over the
#: tags that may appear inside it.
_TOKEN = re.compile(
    r"(?P<comment>\{#.*?#\})"
    r"|\{%\s*(?P<tag>.*?)\s*%\}"
    r"|\{\{\s*(?P<expr>.*?)\s*\}\}",
    re.S,
)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")

#: `for`, the loop variable, `in`, the sequence. Grammar, not a tunable.
_FOR_WORDS = 4


def _lookup(vars: dict[str, Any], dotted: str) -> Any:
    cur: Any = vars
    for part in dotted.split("."):
        if part.startswith("_"):  # the sandbox's rule, kept in the fallback: no dunder walk
            raise SandboxViolation(f"template variable {dotted!r}: private names are refused")
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif hasattr(cur, part):
            cur = getattr(cur, part)
        else:
            raise TemplateError(
                f"template variable {dotted!r} is not defined. Available: {', '.join(sorted(vars))}"
            )
    return cur


def _tokenize(
    text: str, trim_blocks: bool = True, lstrip_blocks: bool = True
) -> list[tuple[str, str]]:
    """Source -> a flat token list, applying Jinja's `trim_blocks` + `lstrip_blocks`."""
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _TOKEN.finditer(text):
        chunk = text[pos : m.start()]
        pos = m.end()
        if m.group("expr") is None and (trim_blocks or lstrip_blocks):
            cut = chunk.rfind("\n")
            if lstrip_blocks and not chunk[cut + 1 :].strip():
                chunk = chunk[: cut + 1]  # lstrip_blocks; cut == -1 leaves ""
            if trim_blocks and text[pos : pos + 1] == "\n":
                pos += 1  # trim_blocks
        if chunk:
            out.append(("text", chunk))
        if m.group("comment") is not None:
            continue
        out.append(
            ("block", m.group("tag")) if m.group("expr") is None else ("var", m.group("expr"))
        )
    if text[pos:]:
        out.append(("text", text[pos:]))
    return out


def _parse(tokens: list[tuple[str, str]]) -> list:
    """Tokens -> a tree, so a block is a SCOPE rather than a pair of markers."""
    root: list = []
    stack: list[tuple[str, list, list]] = [("root", root, root)]
    for kind, val in tokens:
        body = stack[-1][2]
        if kind in ("text", "var"):
            body.append((kind, val))
            continue
        words = val.split()
        head = words[0] if words else ""
        if head == "if":
            node = ["if", val[len("if") :].strip(), [], None]
            body.append(node)
            stack.append(("if", node, node[2]))
        elif head == "else":
            if stack[-1][0] != "if":
                raise TemplateError("{% else %} outside an {% if %}")
            node = stack[-1][1]
            node[3] = []
            stack[-1] = ("if", node, node[3])
        elif head == "endif":
            if stack[-1][0] != "if":
                raise TemplateError("{% endif %} with no open {% if %}")
            stack.pop()
        elif head == "for":
            if len(words) != _FOR_WORDS or words[2] != "in":
                raise TemplateError(f"only `{{% for x in seq %}}` is supported, not {val!r}")
            node = ["for", words[1], words[3], []]
            body.append(node)
            stack.append(("for", node, node[3]))
        elif head == "endfor":
            if stack[-1][0] != "for":
                raise TemplateError("{% endfor %} with no open {% for %}")
            stack.pop()
        else:
            raise TemplateError(
                f"the fallback template engine does not support {{% {val} %}}. "
                f"Install Jinja2 (`pip install jinja2`) for the full language."
            )
    if len(stack) != 1:
        raise TemplateError(f"unclosed {{% {stack[-1][0]} %}} block")
    return root


def _truthy(cond: str, vars: dict[str, Any]) -> bool:
    """`and`, `or`, `not` over names -- the subset the shipped templates use."""
    cond = cond.strip()
    if " or " in cond:
        return any(_truthy(p, vars) for p in cond.split(" or "))
    if " and " in cond:
        return all(_truthy(p, vars) for p in cond.split(" and "))
    if cond.startswith("not "):
        return not _truthy(cond[4:], vars)
    if not _NAME.fullmatch(cond):
        raise TemplateError(
            f"the fallback template engine cannot evaluate {cond!r}; it understands "
            f"names joined by `and`/`or`/`not`. Install Jinja2 for the full language."
        )
    return bool(_lookup(vars, cond))


def _emit(nodes: list, vars: dict[str, Any]) -> str:
    out: list[str] = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            out.append(node[1])
        elif kind == "var":
            expr = node[1]
            if not _NAME.fullmatch(expr):
                raise TemplateError(
                    f"the fallback template engine cannot evaluate {{{{ {expr} }}}}; it "
                    f"understands plain names. Install Jinja2 for the full language."
                )
            out.append(str(_lookup(vars, expr)))
        elif kind == "if":
            out.append(_emit(node[2] if _truthy(node[1], vars) else (node[3] or []), vars))
        elif kind == "for":
            for element in _lookup(vars, node[2]) or []:
                out.append(_emit(node[3], {**vars, node[1]: element}))
    return "".join(out)


def _render_stdlib(text: str, vars: dict[str, Any], keep_trailing_newline: bool = False) -> str:
    """Jinja's common subset, without Jinja, matched to the Jinja `render` environment."""
    if not keep_trailing_newline:
        if text.endswith("\r\n"):
            text = text[:-2]
        elif text.endswith("\n"):
            text = text[:-1]
    return _emit(_parse(_tokenize(text, True, True)), vars)


def _render_file_stdlib(text: str, vars: dict[str, Any]) -> str:
    """`_render_stdlib` in file mode: keep the trailing newline, no trim/lstrip (Jinja's
    `render_from` environment)."""
    return _emit(_parse(_tokenize(text, False, False)), vars)
