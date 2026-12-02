"""Lane and agent names: generated from a template, unique by construction (D-lane-naming-2026-11-11).

The caller supplies the taken names (shard files, lease holders -- derived from the log, never
stored here), the entropy, the host label, and optionally an atomic reservation callback. No
repository, clock, network or coordinator is read here.

Two kinds of name never mix. A name a person or harness DECLARES (`--agent`, `DDFLOW_AGENT`,
`as_agent`) is used as spelled, under today's rule (`core.agentname`): the user's word wins.
A name ddflow GENERATES is `[naming].template` rendered from role, family, host and a short
random suffix, held to lower-case `[a-z0-9-]` (a git branch part, a shard file on a
case-insensitive file system, a tmux session, a DNS label) and to `[naming].max_length`.

Uniqueness: a template must guarantee it for `[naming].scope` (`template_problem`), and a
generated name is always also compared, case-folded, with every taken name, because two
shard files that differ only by case are one file on macOS and Windows. The agent that
already holds a name and resumes keeps it: that is not a collision.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from . import agentname

#: The tokens a name template may use.
NAME_TOKENS = ("role", "family", "host", "rand", "seq")
#: What a generated name may hold outside its tokens: lower-case ASCII letters, digits, '-'.
#: It is a git branch part, a shard file name (case-insensitive file systems), a tmux
#: session and a DNS label, so nothing wider is safe.
NAME_LITERAL = re.compile(r"[a-z0-9-]*")
#: The name scopes a template may have to guarantee uniqueness for.
NAME_SCOPES = ("global", "host", "family")
#: The behaviours when a generated name is already taken.
NAME_COLLISIONS = ("suffix", "refuse")


def name_template_problem(template: Any) -> str:
    """Why ``template`` cannot make lane names, or "". Scope-free: the scope's own
    requirement is `core.naming.template_problem`."""
    if not isinstance(template, str) or not template:
        return "must be a non-empty template string"
    tokens = re.findall(r"\{([^{}]*)\}", template)
    literal = re.sub(r"\{[^{}]*\}", "", template)
    if bad := [t for t in tokens if t not in NAME_TOKENS]:
        known = ", ".join(f"{{{t}}}" for t in NAME_TOKENS)
        return f"unknown token {{{bad[0]}}}; the tokens are {known}"
    if "{" in literal or "}" in literal:
        return "has an unbalanced brace"
    if not NAME_LITERAL.fullmatch(literal):
        bad_c = sorted({c for c in literal if not NAME_LITERAL.fullmatch(c)})[0]
        return (
            f"holds {bad_c!r} outside its tokens: a name is a branch part, a shard file and "
            "a tmux session, so only lower-case ASCII letters, digits and '-' may appear"
        )
    if len(tokens) != len(set(tokens)):
        return "uses a token twice"
    if "role" not in tokens:
        return "needs {role}: the human-readable part"
    if "rand" not in tokens:
        return (
            "needs {rand}: {seq} counts only the names one clone sees and a host label can "
            "alias, so only a random suffix keeps offline clones apart"
        )
    return ""


#: Vowel-free and without 0, 1, 3 (the Kubernetes alphabet), as Kubernetes' generated names:
#: nothing read aloud or typed on a phone is mistaken for another character or for a word.
RAND_ALPHABET = "bcdfghjklmnpqrstvwxz2456789"
#: What an empty role becomes.
DEFAULT_ROLE = "agent"

GENERATED = "generated"
EXPLICIT = "explicit"
RESUMED = "resumed"


class NameRefused(ValueError):
    """A name could not be made or used; the message says why and what to do."""


class NameCollision(NameRefused):
    """The naming policy exhausted its available candidates."""


@dataclass(frozen=True)
class Resolved:
    """A name and where it came from."""

    name: str
    source: str  #: "generated" | "explicit" | "resumed"
    #: A warning worth showing (an explicit name that is a case twin of a taken one), or "".
    note: str = ""


def fold(name: str) -> str:
    """The form names are compared in: case-folded."""
    return name.casefold()


def clean(part: str, limit: int | None = None) -> str:
    """``part`` as a name part: lower-case, every run of characters outside ``[a-z0-9]``
    one ``-``, no edge dashes, cut to ``limit``."""
    text = re.sub(r"[^a-z0-9]+", "-", str(part).lower()).strip("-")
    if limit is not None:
        text = text[:limit].strip("-")
    return text


def _knobs(cfg: Any) -> Any:
    """A full Config or just its NamingConfig as passed by a pure planner."""
    try:
        policy = cfg.naming
    except AttributeError:
        return cfg
    return policy


def host_part(cfg: Any, hostname: str) -> str:
    """This machine's label: `[naming].host_label`, else the first label of ``hostname``."""
    policy = _knobs(cfg)
    return clean(policy.host_label or hostname.split(".", maxsplit=1)[0], policy.host_length)


def template_problem(template: str, scope: str) -> str:
    """Why ``template`` does not guarantee uniqueness for ``scope``, or ""."""
    if problem := name_template_problem(template):
        return problem
    tokens = set(re.findall(r"\{([^{}]*)\}", template))
    # name_template_problem already requires {rand}: {seq} counts only the names one clone
    # sees and a host label can alias, so neither makes two offline clones differ.
    if scope == "family" and "family" not in tokens:
        return "is not unique within a family ([naming].scope = family): it needs {family}"
    return ""


def name_problem(name: str, *, max_length: int | None = None) -> str:
    """Why ``name`` is not a safe GENERATED name, or "": the generated charset and shape."""
    if not name:
        return "is empty"
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name):
        return "must be lower-case letters and digits in groups joined by single '-'"
    if max_length is not None and len(name) > max_length:
        return f"is {len(name)} characters, over the {max_length} allowed"
    return ""


def draw_rand(length: int, draw: Callable[[str], str] | None = None) -> str:
    """``length`` characters of `RAND_ALPHABET`; ``draw(alphabet)`` yields one (tests)."""
    pick = draw or secrets.choice
    return "".join(pick(RAND_ALPHABET) for _ in range(length))


def _join(template: str, values: dict[str, str]) -> str:
    """``template`` with its tokens filled; an empty token drops out with its dash."""
    out = re.sub(r"\{([^{}]*)\}", lambda m: values[m.group(1)], template)
    return re.sub(r"-{2,}", "-", out).strip("-")


def render(cfg: Any, *, role: str, family: str, host: str, rand: str = "", seq: int = 0) -> str:
    """The template filled and shortened to `[naming].max_length`: {role}, then {family},
    lose characters first; {host}, {rand} and {seq} are never cut."""
    policy = _knobs(cfg)
    values = {
        "role": clean(role) or DEFAULT_ROLE,
        "family": clean(family),
        "host": clean(host, policy.host_length),
        "rand": rand,
        "seq": str(seq) if seq else "",
    }
    name = _join(policy.template, values)
    for key in ("role", "family"):
        over = len(name) - policy.max_length
        if over <= 0:
            break
        keep = max(len(values[key]) - over, 1 if key == "role" else 0)
        values[key] = values[key][:keep].strip("-")
        name = _join(policy.template, values)
    if len(name) > policy.max_length:
        raise NameRefused(
            f"the name {name!r} is {len(name)} characters, over [naming].max_length "
            f"{policy.max_length} even with {{role}} and {{family}} cut: shorten the host label "
            "or the template, or raise max_length (at most 63)"
        )
    return name


def generate(
    cfg: Any,
    *,
    role: str,
    family: str = "",
    host: str = "",
    hostname: str = "",
    taken: Iterable[str] = (),
    current: str = "",
    draw: Callable[[str], str] | None = None,
    reserve: Callable[[str], None] | None = None,
) -> Resolved:
    """A name for a lane or agent ddflow names itself.

    ``host`` is the host label, or ``hostname`` the OS name it is derived from (`host_part`); ``taken`` is every name in use (shard files, lease holders). ``current`` is the name
    this same agent already holds: a valid one is kept (resume, restart and re-claim
    change nothing). Otherwise the template is rendered; a taken result is re-drawn
    (`on_collision = suffix`) up to `[naming].max_tries` times, or refused (`refuse`).
    ``reserve`` atomically takes a candidate before it is returned, raising FileExistsError
    when another launcher won the same name. Static and atomic collisions share the same
    retry bound; any other reservation error propagates."""
    policy = _knobs(cfg)
    host = host or (host_part(cfg, hostname) if hostname else "")
    if current and agentname.is_valid(current):
        # Before the template is read: a restart changes nothing, whatever the template says
        # now. `current` was valid when this agent first held it, and the wider explicit
        # rule (`core.agentname`, [A-Za-z0-9._-]) admits every legacy name such as
        # `Monster3-x-7267fe`, so the generated-only `name_problem` would drop it. A case
        # twin among the taken names is noted, as for a declared name.
        return Resolved(current, RESUMED, _twin_note(current, taken))
    if problem := template_problem(policy.template, policy.scope):
        raise NameRefused(f"[naming].template {policy.template!r} {problem}")
    used = {fold(t) for t in taken}
    uses_rand = "{rand}" in policy.template
    name = ""
    for attempt in range(1, policy.max_tries + 1):
        name = render(
            cfg,
            role=role,
            family=family,
            host=host,
            rand=draw_rand(policy.rand_length, draw) if uses_rand else "",
            seq=attempt if "{seq}" in policy.template else 0,
        )
        if problem := name_problem(name, max_length=policy.max_length):
            raise NameRefused(f"the generated name {name!r} {problem}: change [naming].template")
        collision = fold(name) in used
        if not collision and reserve is not None:
            try:
                reserve(name)
            except FileExistsError:
                collision = True
        if not collision:
            return Resolved(name, GENERATED)
        used.add(fold(name))
        if policy.on_collision == "refuse":
            raise NameCollision(
                f"the name {name!r} is already taken by another agent "
                "([naming].on_collision = refuse): launch again for a new suffix, or set "
                "on_collision = suffix"
            )
    raise NameCollision(
        f"no free name after {policy.max_tries} tries for {name or policy.template!r}: widen the template with "
        "{rand} or a longer [naming].rand_length"
    )


def declared(name: str, taken: Iterable[str] = ()) -> Resolved:
    """A name a person or harness declared: used AS SPELLED (it keeps `core.agentname`'s
    rule, wider than a generated name, so every existing name such as ``lane3-kilo`` or
    ``Monster3-x-7267fe`` stays valid). Never rewritten; a case twin of a taken name is
    noted, because the two are one shard file on a case-insensitive file system."""
    if not agentname.is_valid(name):
        raise NameRefused(agentname.refusal(name))
    return Resolved(name, EXPLICIT, _twin_note(name, taken))


def _twin_note(name: str, taken: Iterable[str]) -> str:
    """A warning when ``name`` differs only by case from a taken name, else ""."""
    twins = sorted(t for t in set(taken) if t != name and fold(t) == fold(name))
    if not twins:
        return ""
    return (
        f"{name!r} differs only by case from the taken name {twins[0]!r}: one shard file on "
        "a case-insensitive file system"
    )
