# Security and hardening

What ddflow refuses on its own, so that text from a clone, an org layer or an imported pack cannot act with your rights. Part of the ddflow [README](../../README.md).

## Templates run in a sandbox

Prompts (`.ddflow/prompts/*.md`, `prompts/commands/`, `[[macro]]` bodies), the lane provider templates and every other text template render through the `Templates` port. That port builds a Jinja **immutable sandbox** (`ImmutableSandboxedEnvironment`) with the same settings as before (`StrictUndefined`, no autoescape for markdown), so:

- a private or dunder attribute is refused: `{{ ''.__class__.__mro__ }}`, `{{ cycler.__init__.__globals__ }}`, `{{ x['__class__'] }}`, `{{ x|attr('__class__') }}`;
- a template may **call** only what is on a short allow-list: the Jinja globals (`range`, `dict`, `cycler`, `joiner`, `namespace`), macros the template defines, `loop(...)`, `loop.cycle(...)`, `cycler.next()`, `super()`, and the built-in methods of plain values (`str`, `bytes`, numbers, `list`, `tuple`, `dict`, `set`, `date`/`datetime`/`timedelta`, `Decimal`), such as `'a b'.split()` or `d.items()`. A function or a method of an object the caller put in the render variables is **not** callable from a template;
- a list, dict or set cannot be changed from a template (`items.append(...)`, `d.update(...)`);
- `lipsum` is removed (it is backed by `random`; a prompt must render the same twice).

Filters and tests are ddflow's or Jinja's own and are not affected.

A refusal is a `TemplateError` (class `SandboxViolation`), never a traceback. It names the template, the line and the expression, and Jinja's reason, which names a type and never a variable's value:

```
template review_user line 3: refused by the template sandbox in `{{ x.__class__ }}`: access to attribute '__class__' of 'int' object is unsafe.
```

Over `ddflow prompts get`, MCP `prompts/get` and `ddflow review` that text is what you see. To fix such a template, call a filter instead of an attribute (`{{ x|string }}`, `{{ items|length }}`), or pass the computed value in the render variables.

### The fallback renderer

When Jinja2 is not installed the strict stdlib renderer is used. It understands plain names, `if` and `for`, and refuses a name with a segment that starts with `_`.

### Known limits

- The sandbox stops access to Python internals and calls to anything off the allow-list. It does **not** bound CPU or memory: `{{ 'a' * 100000000 }}` or a very large `range` still allocate. The document export engine has size ceilings of its own (`ddflow export`); prompts do not.
- A template file can still `{% include %}` or `{% import %}` another file from the loader's directory; the lane file templates load only from their own package directory, and string prompts have no loader.
- The caller's render variables are data the shipped code chose; a template can read their public attributes.

The earlier position that `.ddflow/prompts` is trusted code is superseded for rendering: a prompt file is now text with a bounded vocabulary, not a program. Hooks and scripts you commit remain code, and are as trusted as the repository.
