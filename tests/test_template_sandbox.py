"""B7c5f77dd3e: a template from a clone, an org layer or a pack must not reach Python.

Prompt and file templates render in Jinja's immutable sandbox with a short allow-list of
what a template may call. A refusal names the template and the line and is a
`TemplateError`, never a traceback. The table rows are the probes the bug filed, plus the
usual escape routes (dunder chains, a caller's function, mutation); each renders on an
unsandboxed `jinja2.Environment` and is refused here.
"""

from __future__ import annotations

import pytest

from ddflow.adapters import templates as T
from ddflow.services import prompts as P

jinja2 = pytest.importorskip("jinja2")


def _danger() -> str:  # a function a caller put in the render variables
    raise AssertionError("a template called a caller-supplied function")


class _Thing:
    _secret = "private state"

    def method(self) -> str:
        raise AssertionError("a template called a method of a caller's object")


class _Callable:
    def __call__(self) -> str:
        raise AssertionError("a template called a caller-supplied callable object")


class _EvilDict(dict):
    def get(self, key, default=None):  # a Python override of a builtin method
        raise AssertionError("a template called a Python override on a dict subclass")


def _vars() -> dict:
    """Fresh variables per use: the unsandboxed rows really do mutate them."""
    return {
        "danger": _danger,
        "callme": _Callable(),
        "thing": _Thing(),
        "lam": lambda: 1,
        "items": [1, 2],
        "x": 1,
        "d": {"k": "v"},
        "evil": _EvilDict(),
    }


#: (why, template text): every one renders on a plain jinja2.Environment.
ESCAPES = [
    ("the filed probe: type walk", "{{ ''.__class__.__mro__[1].__subclasses__()|length }}"),
    ("the filed probe: cycler globals", "{{ cycler.__init__.__globals__.os.getpid() }}"),
    ("dunder attribute of an int", "{{ x.__class__ }}"),
    ("function globals", "{{ range.__class__.__name__ }}"),
    ("dunder item syntax", "{{ x['__class__'] }}"),
    ("getattr filter", "{{ x|attr('__class__') }}"),
    ("tuple base", "{{ ().__class__.__base__ }}"),
    ("private attribute", "{{ thing._secret }}"),
    ("a caller's function", "{{ danger() }}"),
    ("a callable object", "{{ callme() }}"),
    ("a lambda", "{{ lam() }}"),
    ("format string attribute walk", "{{ '{0.__class__}'.format(x) }}"),
    ("format_map attribute walk", "{{ '{a.__class__}'.format_map({'a': x}) }}"),
    ("an override on a dict subclass", "{{ evil.get('k') }}"),
    ("a method of a caller's object", "{{ thing.method() }}"),
    ("mutation of a list", "{% set _u = items.append(3) %}{{ items }}"),
    ("mutation of a dict", "{% set _u = d.update({'a': 1}) %}{{ d }}"),
]


@pytest.mark.parametrize("why,text", ESCAPES, ids=[e[0] for e in ESCAPES])
def test_an_escape_is_refused_not_rendered(why, text):
    with pytest.raises(T.TemplateError) as err:
        T.DEFAULT.render(text, **_vars())
    assert isinstance(err.value, T.SandboxViolation), why


@pytest.mark.parametrize("why,text", ESCAPES, ids=[e[0] for e in ESCAPES])
def test_the_plain_environment_ran_it(why, text):
    """The table is honest: each row renders with no sandbox (so the fix is what stops it)."""
    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    try:
        env.from_string(text).render(**_vars())
    except AssertionError:
        pass  # it called the caller's function: that is the escape
    except jinja2.TemplateError as exc:  # pragma: no cover
        pytest.fail(f"{why}: refused even without the sandbox: {exc}")


def test_a_refusal_names_the_template_and_the_expression():
    text = "line one\nsecond {{ x.__class__ }} here\n"
    with pytest.raises(T.TemplateError) as err:
        P.render(P.Template("my_prompt", text, "project", None), **_vars())
    msg = str(err.value)
    assert "my_prompt" in msg
    assert "sandbox" in msg
    assert "line 2" in msg
    assert "x.__class__" in msg
    assert "Traceback" not in msg


def test_a_refusal_from_a_file_template_names_the_file(tmp_path):
    (tmp_path / "evil.md.j2").write_text("ok\n{{ x.__class__ }}\n", encoding="utf-8")
    with pytest.raises(T.SandboxViolation) as err:
        T.DEFAULT.render_from(tmp_path, "evil.md.j2", x=1)
    msg = str(err.value)
    assert "evil.md.j2" in msg and "line 2" in msg and "x.__class__" in msg


def test_an_include_refusal_names_the_included_file(tmp_path):
    (tmp_path / "main.md").write_text("fine\n{% include 'evil.md' %}\n", encoding="utf-8")
    (tmp_path / "evil.md").write_text("a\nb {{ x.__class__ }}\n", encoding="utf-8")
    with pytest.raises(T.SandboxViolation) as err:
        T.DEFAULT.render_from(tmp_path, "main.md", x=1)
    msg = str(err.value)
    assert "evil.md" in msg and "line 2" in msg and "x.__class__" in msg


def test_a_long_offending_line_is_cut():
    text = "{{ x.__class__ }}" + "a" * 5000
    with pytest.raises(T.SandboxViolation) as err:
        T.DEFAULT.render(text, x=1)
    assert len(str(err.value)) < 600


def test_the_message_never_carries_a_variable_value():
    secret = "sk-live-SECRET-VALUE-123"
    with pytest.raises(T.SandboxViolation) as err:
        T.DEFAULT.render("{{ token.__class__ }}", token=secret)
    assert secret not in str(err.value)


#: What the shipped templates and a project's reasonable overrides use: must keep working.
LEGIT = [
    ("{{ name|upper }}", "WORLD"),
    ("{% for i in items %}{{ i }},{% endfor %}", "1,2,"),
    ("{{ items|join('-') }}", "1-2"),
    ("{{ 'a b'.split()|length }}", "2"),
    ("{{ d.get('k') }}", "v"),
    ("{% for k, v in d.items() %}{{ k }}={{ v }}{% endfor %}", "k=v"),
    ("{{ range(3)|list }}", "[0, 1, 2]"),
    ("{{ dict(a=1)['a'] }}", "1"),
    (
        "{% set n = namespace(c=0) %}{% for i in items %}{% set n.c = n.c + i %}{% endfor %}{{ n.c }}",
        "3",
    ),
    ("{% macro m(a) %}<{{ a }}>{% endmacro %}{{ m('z') }}", "<z>"),
    ("{{ '%s!' % name }}", "world!"),
    ("{{ '{}!'.format(name) }}", "world!"),
    ("{% set c = cycler('a', 'b') %}{{ c.next() }}{{ c.next() }}", "ab"),
    ("{% for i in items %}{{ loop.index }}{% endfor %}", "12"),
    ("{{ (name ~ '/' ~ 'm') | tojson }}", '"world/m"'),
    ("{% if name is defined and name %}y{% endif %}", "y"),
    ("{{ items|map('string')|list }}", "['1', '2']"),
]


@pytest.mark.parametrize("text,want", LEGIT, ids=[t for t, _ in LEGIT])
def test_ordinary_templates_still_render(text, want):
    assert T.DEFAULT.render(text, name="world", items=[1, 2], d={"k": "v"}) == want


def test_strict_undefined_is_kept():
    with pytest.raises(T.TemplateError):
        T.DEFAULT.render("{{ nope }}")


def test_a_sandbox_violation_is_still_a_template_error_for_callers():
    assert issubclass(T.SandboxViolation, T.TemplateError)


def test_the_stdlib_fallback_does_not_walk_dunder_names():
    with pytest.raises(T.TemplateError):
        T._render_stdlib("{{ x.__class__ }}", {"x": 1})


def test_a_project_prompt_override_cannot_run_code(tmp_path):
    """The end to end of the bug: `.ddflow/prompts/<name>.md` with the filed probe."""
    prompts = tmp_path / ".ddflow" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "review_user.md").write_text(
        "{{ cycler.__init__.__globals__.os.getpid() }}\n", encoding="utf-8"
    )
    tmpl = P.resolve("review_user", tmp_path)
    assert tmpl.source == "project"
    with pytest.raises(P.TemplateError) as err:
        P.render(tmpl)
    assert "review_user" in str(err.value) and "sandbox" in str(err.value)
